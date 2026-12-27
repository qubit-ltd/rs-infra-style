// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Copyright checks and explicit project-local file updates.

use std::fs;
use std::io::ErrorKind;
use std::io::Write;
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;
use tempfile::Builder;

use crate::Diagnostic;
use crate::analysis;
use crate::check_discovery;

/// Checks the copyright headers of project-owned Rust sources.
///
/// # Parameters
///
/// * `project` - Repository root whose configuration and sources are read.
/// * `source_dir` - Optional explicit production source root.
/// * `test_dir` - Optional explicit test root.
/// * `standards` - Optional immutable standard snapshot to verify.
///
/// # Returns
///
/// Returns a `DOC-001` diagnostic for each source with a nonconforming header.
///
/// # Errors
///
/// Returns an error if discovery fails or a required input cannot be read.
pub fn check_headers(
    project: &Path,
    source_dir: Option<&Path>,
    test_dir: Option<&Path>,
    standards: Option<&Path>,
) -> Result<Vec<Diagnostic>> {
    let project = project.canonicalize()?;
    let files = check_discovery::discover(&project, source_dir, test_dir)?;
    analysis::header_diagnostics(&project, &files, standards)
}

/// Writes the selected license template to the project root's `LICENSE`.
/// An identical regular file already satisfies the operation.
///
/// # Parameters
///
/// * `project` - Repository root that supplies the copyright configuration.
/// * `replace` - Allows atomic replacement of different regular-file contents.
///
/// # Errors
///
/// Returns an error if rendering fails, the destination is not a regular file,
/// replacement was not allowed, or the file could not be installed.
pub fn write_license(project: &Path, replace: bool) -> Result<()> {
    let project = project.canonicalize()?;
    let path = project.join("LICENSE");
    let rendered = analysis::render_license(&project)?;
    let Some(metadata) = regular_file(&path)? else {
        return write_atomically(&path, &rendered, None);
    };
    let existing = fs::read(&path).with_context(|| format!("cannot read {}", path.display()))?;
    if existing == rendered.as_bytes() {
        return Ok(());
    }
    if !replace {
        bail!(
            "{} has different contents; use --replace to overwrite it",
            path.display()
        );
    }
    write_atomically(&path, &rendered, Some((&metadata, &existing)))
}

/// Plans all unambiguous edits before writing any source in the selection.
///
/// # Parameters
///
/// * `project` - Canonical repository root used to resolve selected paths.
/// * `source_dir` - Optional explicit production source root.
/// * `test_dir` - Optional explicit test root.
///
/// # Errors
///
/// Returns an error for an ambiguous edit, unsafe path, or unsuccessful write.
pub(crate) fn repair_headers(project: &Path, source_dir: Option<&Path>, test_dir: Option<&Path>) -> Result<()> {
    let files = check_discovery::discover(project, source_dir, test_dir)?;
    let edits = analysis::header_edits(project, &files)?;
    for (relative, original, updated) in edits {
        analysis::validate_no_symlink(project, &relative)?;
        let path = project.join(relative);
        let metadata = regular_file(&path)?.with_context(|| format!("missing source file {}", path.display()))?;
        write_atomically(&path, &updated, Some((&metadata, original.as_bytes())))?;
    }
    Ok(())
}

/// Reads destination metadata without following a symbolic link.
///
/// # Parameters
///
/// * `path` - Destination to inspect.
///
/// # Returns
///
/// Returns the file metadata or `None` if the destination is missing.
///
/// # Errors
///
/// Returns an error for a symbolic link, a nonregular file, or unreadable
/// metadata.
pub(crate) fn regular_file(path: &Path) -> Result<Option<fs::Metadata>> {
    match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.file_type().is_symlink() => bail!("{} is a symbolic link", path.display()),
        Ok(metadata) if metadata.is_file() => Ok(Some(metadata)),
        Ok(_) => bail!("{} is not a regular file", path.display()),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error).with_context(|| format!("cannot inspect {}", path.display())),
    }
}

/// Writes a sibling temporary file and installs it at the destination.
///
/// # Parameters
///
/// * `path` - Destination inside the project.
/// * `contents` - Complete contents to install.
/// * `original` - Existing file metadata and expected contents for replacement.
///   Use `None` to create a file without overwriting an existing path.
///
/// # Errors
///
/// Returns an error when staging fails, the destination changed during staging,
/// or the staged file cannot be installed.
pub(crate) fn write_atomically(path: &Path, contents: &str, original: Option<(&fs::Metadata, &[u8])>) -> Result<()> {
    let parent = path.parent().context("destination has no parent directory")?;
    let mut builder = Builder::new();
    builder.prefix(".rs-infra-style-");
    #[cfg(unix)]
    if original.is_none() {
        builder.permissions(fs::Permissions::from_mode(0o666));
    }
    let mut temporary = builder
        .tempfile_in(parent)
        .with_context(|| format!("cannot create a temporary file for {}", path.display()))?;
    temporary
        .write_all(contents.as_bytes())
        .with_context(|| format!("cannot stage contents for {}", path.display()))?;
    if let Some((metadata, expected)) = original {
        temporary
            .as_file()
            .set_permissions(metadata.permissions())
            .with_context(|| format!("cannot preserve permissions for {}", path.display()))?;
        if regular_file(path)?.is_none()
            || fs::read(path).with_context(|| format!("cannot read {}", path.display()))? != expected
        {
            bail!("{} changed before it could be replaced", path.display());
        }
        temporary.persist(path)
    } else {
        temporary.persist_noclobber(path)
    }
    .with_context(|| format!("cannot install {}", path.display()))?;
    Ok(())
}
