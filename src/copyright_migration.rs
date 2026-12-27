// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Deterministic migration of repository Rust headers and copyright settings.

use std::collections::BTreeSet;
use std::fs;
use std::io::ErrorKind;
use std::path::Path;
use std::process::Command;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;

use crate::analysis;
use crate::analysis::internal::copyright_config::CONFIG;
use crate::analysis::internal::copyright_config::CopyrightConfig;
use crate::analysis::internal::copyright_config::LEGACY_CONFIG;
use crate::analysis::internal::copyright_config::read_config;
use crate::analysis::internal::header_policy::HeaderPolicy;
use crate::analysis::internal::header_policy::current_year;
use crate::copyright_operations::regular_file;
use crate::copyright_operations::write_atomically;

/// Parameters for an explicit repository-wide copyright migration.
pub struct CopyrightMigration {
    /// Bundled Rust header template name.
    pub template: String,
    /// Optional replacement for the current project owner.
    pub owner: Option<String>,
    /// Optional replacement for the current starting year.
    pub minimum_year: Option<u16>,
    /// Optional replacement for the current license identifier.
    pub license: Option<String>,
    /// Fixed year to render, overriding even accepted historical years.
    pub year: Option<u16>,
}

impl CopyrightMigration {
    /// Prepares a complete migration and applies it unless previewing.
    ///
    /// # Parameters
    ///
    /// * `project` - Root of the Git repository to migrate.
    /// * `dry_run` - Return the change list without writing files.
    ///
    /// # Returns
    ///
    /// Returns the repository-relative paths that differ from the result.
    ///
    /// # Errors
    ///
    /// Returns an error for an invalid policy, an ambiguous source header,
    /// an unsafe path, or a failed write.
    pub fn apply(self, project: &Path, dry_run: bool) -> Result<Vec<String>> {
        let project = project.canonicalize()?;
        let files = repository_sources(&project)?;
        let old_config = read_config(&project, CONFIG)?;
        let old_legacy = read_config(&project, LEGACY_CONFIG)?;
        let (mut config, previous_source) = CopyrightConfig::load(&project)?;
        let previous = HeaderPolicy::from_config(config.clone(), previous_source)?;
        if let Some(owner) = self.owner {
            config.owner = owner;
        }
        if let Some(minimum_year) = self.minimum_year {
            config.minimum_year = minimum_year;
        }
        if let Some(license) = self.license {
            config.license = license;
        }
        config.header = Some([("template".into(), self.template)].into());
        let new_config = toml::to_string(&config)?;
        let policy = HeaderPolicy::from_config(config, CONFIG)?;
        let rendered = policy.render_header(self.year.unwrap_or_else(current_year))?;

        let mut edits = Vec::new();
        for path in files {
            let before = String::from_utf8(analysis::read_safe(&project, &path)?).with_context(|| path.clone())?;
            let header = (self.year.is_some() || !policy.accepts(&before)).then_some(rendered.as_str());
            if let Some(after) = policy
                .migrate_source(&before, &previous, header)
                .with_context(|| path.clone())?
                && before != after
            {
                edits.push((path, Some(before), after));
            }
        }

        if read_config(&project, CONFIG)? != old_config || read_config(&project, LEGACY_CONFIG)? != old_legacy {
            bail!("copyright configuration changed while planning the migration");
        }
        if old_config.as_deref() != Some(&new_config) {
            edits.push((CONFIG.into(), old_config, new_config));
        }
        if previous_source == LEGACY_CONFIG {
            let before = old_legacy.context("legacy copyright config disappeared")?;
            edits.push((LEGACY_CONFIG.into(), Some(before), "format = 1\n".into()));
        }
        if !dry_run {
            apply_edits(&project, &edits)?;
        }
        Ok(edits.into_iter().map(|(path, _, _)| path).collect())
    }
}

/// Enumerates the Git index and unignored worktree Rust source files.
///
/// # Parameters
///
/// * `project` - Canonical Git repository root.
///
/// # Errors
///
/// Returns an error for a non-root path, a Git failure, or invalid paths.
fn repository_sources(project: &Path) -> Result<BTreeSet<String>> {
    let prefix = Command::new("git")
        .arg("-C")
        .arg(project)
        .args(["rev-parse", "--show-prefix"])
        .output()?;
    if !prefix.status.success() || !prefix.stdout.iter().all(u8::is_ascii_whitespace) {
        bail!("--project must point to the Git repository root: {}", project.display());
    }
    let output = Command::new("git")
        .arg("-C")
        .arg(project)
        .args(["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
        .output()?;
    if !output.status.success() {
        bail!(
            "could not enumerate repository Rust files: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    let mut files = BTreeSet::new();
    for name in output
        .stdout
        .split(|byte| *byte == 0)
        .filter(|name| name.ends_with(b".rs"))
    {
        let path = std::str::from_utf8(name).context("non-UTF-8 Rust path")?;
        analysis::validate_relative(path)?;
        analysis::validate_no_symlink(project, path)?;
        match fs::symlink_metadata(project.join(path)) {
            Ok(metadata) if metadata.is_dir() => {} // A gitlink is not a source file.
            Ok(_) => {
                files.insert(path.to_owned());
            }
            Err(error) if error.kind() == ErrorKind::NotFound => {} // Deleted tracked file.
            Err(error) => return Err(error).with_context(|| path.to_owned()),
        }
    }
    Ok(files)
}

/// Applies planned edits and restores earlier files if a later write fails.
///
/// # Parameters
///
/// * `project` - Canonical repository root.
/// * `edits` - Relative paths, expected prior content, and replacement content.
///   The new configuration is installed before clearing the legacy override.
///
/// # Errors
///
/// Returns the write failure and any failures while restoring previous files.
fn apply_edits(project: &Path, edits: &[(String, Option<String>, String)]) -> Result<()> {
    for (index, (relative, before, after)) in edits.iter().enumerate() {
        if let Err(error) = write_edit(project, relative, before.as_deref(), after) {
            let mut restoration_errors = Vec::new();
            for (previous, original, written) in edits[..index].iter().rev() {
                let result = if let Some(original) = original {
                    write_edit(project, previous, Some(written), original)
                } else {
                    remove_created_config(project, written)
                };
                if let Err(restore) = result {
                    restoration_errors.push(format!("{restore:#}"));
                }
            }
            if restoration_errors.is_empty() {
                return Err(error);
            }
            bail!("{error:#}; could not restore: {}", restoration_errors.join(", "));
        }
    }
    Ok(())
}

/// Installs an edit only if the destination still has its expected state.
///
/// # Parameters
///
/// * `project` - Canonical repository root.
/// * `relative` - Project-relative target.
/// * `before` - Expected prior content, or absence for a new configuration.
/// * `after` - Replacement text.
///
/// # Errors
///
/// Returns an error for changed, unsafe, or unwritable paths.
fn write_edit(project: &Path, relative: &str, before: Option<&str>, after: &str) -> Result<()> {
    analysis::validate_no_symlink(project, relative)?;
    let path = project.join(relative);
    let expected = if let Some(before) = before {
        let metadata = regular_file(&path)?.with_context(|| format!("destination disappeared: {relative}"))?;
        Some((metadata, before.as_bytes()))
    } else {
        fs::create_dir_all(path.parent().context("destination has no parent")?)?;
        None
    };
    write_atomically(
        &path,
        after,
        expected.as_ref().map(|(metadata, bytes)| (metadata, *bytes)),
    )
    .with_context(|| relative.to_owned())
}

/// Rolls back the new configuration if it still contains the generated text.
///
/// # Parameters
///
/// * `project` - Canonical repository root.
/// * `written` - Expected contents of the configuration created in this run.
///
/// # Errors
///
/// Returns an error if the created configuration changed or cannot be removed.
fn remove_created_config(project: &Path, written: &str) -> Result<()> {
    if analysis::read_safe(project, CONFIG)?.as_slice() != written.as_bytes() {
        bail!("{CONFIG} changed after creation and was retained");
    }
    fs::remove_file(project.join(CONFIG)).with_context(|| format!("could not roll back newly created {CONFIG}"))
}
