// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Parsing and compatibility for project copyright configuration.

use std::collections::BTreeMap;
use std::fs;
use std::io::ErrorKind;
use std::path::Path;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;
use serde::Deserialize;
use serde::Serialize;
use toml::Table;
use toml::Value;

use crate::analysis::read_safe;
use crate::analysis::validate_no_symlink;

pub(crate) const CONFIG: &str = ".infra/style/copyright.toml";
pub(crate) const LEGACY_CONFIG: &str = ".infra/style/analysis.toml";

/// Project values used to select and render copyright templates.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CopyrightConfig {
    /// Supported configuration format.
    format: u32,
    /// Literal copyright holder.
    pub(crate) owner: String,
    /// Earliest year accepted in a header.
    pub(crate) minimum_year: u16,
    /// Optional explanation recorded in diagnostics.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) reason: Option<String>,
    /// License identifier or private policy.
    pub(crate) license: String,
    /// Optional named header selection.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) header: Option<BTreeMap<String, String>>,
}

impl Default for CopyrightConfig {
    /// Uses the existing Haixing Hu Apache-2.0 policy beginning in 2025.
    fn default() -> Self {
        Self {
            format: 1,
            owner: "Haixing Hu".into(),
            minimum_year: 2025,
            reason: None,
            license: "Apache-2.0".into(),
            header: None,
        }
    }
}

impl CopyrightConfig {
    /// Reads project copyright parameters and their source.
    ///
    /// # Parameters
    ///
    /// * `project` - Project root containing the optional configuration files.
    ///
    /// # Errors
    ///
    /// Returns an error for invalid files or competing project policies.
    pub(crate) fn load(project: &Path) -> Result<(Self, &'static str)> {
        let config = read_config(project, CONFIG)?;
        let legacy = load_legacy_header(project).context(LEGACY_CONFIG)?;
        if let Some(text) = config {
            if legacy.is_some() {
                bail!("{CONFIG} and {LEGACY_CONFIG} [header] both declare copyright rules");
            }
            let config: Self = toml::from_str(&text).context(CONFIG)?;
            if config.format != 1 {
                bail!("{CONFIG} requires format = 1");
            }
            Ok((config, CONFIG))
        } else if let Some(mut legacy) = legacy {
            legacy.insert("format".into(), Value::Integer(1));
            legacy.insert("license".into(), Value::String("Apache-2.0".into()));
            let config: Self = Value::Table(legacy).try_into().context(LEGACY_CONFIG)?;
            Ok((config, LEGACY_CONFIG))
        } else {
            Ok((Self::default(), "default copyright policy"))
        }
    }

    /// Returns the selected template when a project specifies one.
    ///
    /// # Errors
    ///
    /// Returns an error for empty or unsupported header table entries.
    pub(super) fn template(&self) -> Result<Option<&str>> {
        let Some(header) = &self.header else {
            return Ok(None);
        };
        match header.get("template") {
            Some(name) if header.len() == 1 => Ok(Some(name.as_str())),
            _ => bail!("[header] requires a single template field"),
        }
    }
}

/// Reads parameters from the optional legacy header table.
///
/// # Parameters
///
/// * `project` - Project root used to locate the legacy configuration.
///
/// # Errors
///
/// Returns an error if the legacy format or fields are invalid.
fn load_legacy_header(project: &Path) -> Result<Option<Table>> {
    let Some(text) = read_config(project, LEGACY_CONFIG)? else {
        return Ok(None);
    };
    let mut table: Table = toml::from_str(&text)?;
    let header = table.remove("header");
    if table.remove("format") != Some(Value::Integer(1)) || !table.is_empty() {
        bail!("expected format = 1 and optional [header]");
    }
    let Some(header) = header else {
        return Ok(None);
    };
    let Value::Table(header) = header else {
        bail!("[header] must be a table");
    };
    if header
        .keys()
        .any(|key| !matches!(key.as_str(), "owner" | "minimum_year" | "reason"))
        || !header.contains_key("reason")
    {
        bail!("[header] requires owner, minimum_year and a nonempty reason");
    }
    Ok(Some(header))
}

/// Reads an optional ordinary configuration file without following symlinks.
///
/// # Parameters
///
/// * `project` - Directory containing the configuration.
/// * `relative` - Project-relative configuration path.
///
/// # Errors
///
/// Returns an error for unsafe paths and unreadable or non-UTF-8 files.
pub(crate) fn read_config(project: &Path, relative: &str) -> Result<Option<String>> {
    validate_no_symlink(project, relative).with_context(|| relative.to_owned())?;
    match fs::symlink_metadata(project.join(relative)) {
        Ok(_) => Ok(Some(
            String::from_utf8(read_safe(project, relative)?).with_context(|| relative.to_owned())?,
        )),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error).with_context(|| relative.to_owned()),
    }
}
