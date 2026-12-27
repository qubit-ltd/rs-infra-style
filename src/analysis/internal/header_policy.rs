// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Project configuration for the copyright header and license templates.

use std::path::Path;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;

use super::copyright_config::CopyrightConfig;
use super::header_template::HeaderTemplate;
use super::header_template::ordinary_comment;
use super::header_template::render_year;
use super::header_template::resolve_parameters;
use crate::analysis::standard_template;

/// Resolved project copyright policy shared by checks and writes.
pub(crate) struct HeaderPolicy {
    /// Parsed, validated header template.
    header: HeaderTemplate,
    /// Parameters also consumed by the license template.
    config: CopyrightConfig,
    /// Source, template and reason recorded in the analyzer coverage.
    pub(crate) evidence: String,
}

impl HeaderPolicy {
    /// Loads the project's policy and resolves its named header template.
    ///
    /// # Parameters
    ///
    /// * `project` - Root of the project supplying copyright configuration.
    ///
    /// # Errors
    ///
    /// Returns an error for malformed configuration or an invalid template.
    pub(crate) fn load(project: &Path) -> Result<Self> {
        let (config, source) = CopyrightConfig::load(project)?;
        Self::from_config(config, source).with_context(|| source.to_owned())
    }

    /// Resolves the named template using the selected license and placeholders.
    ///
    /// # Parameters
    ///
    /// * `config` - Project values for template selection and substitution.
    /// * `source` - Configuration path or default policy description.
    ///
    /// # Errors
    ///
    /// Returns an error for invalid parameter values or an incompatible
    /// template.
    pub(crate) fn from_config(config: CopyrightConfig, source: &str) -> Result<Self> {
        if config.owner.is_empty()
            || config.owner.trim() != config.owner
            || config.owner.chars().any(char::is_control)
            || config.owner.contains(['{', '}'])
            || config.reason.as_ref().is_some_and(|reason| reason.trim().is_empty())
            || !(1000..=9999).contains(&config.minimum_year)
        {
            bail!(
                "copyright requires a safe single-line owner, four-digit minimum_year and nonempty reason when supplied"
            );
        }
        validate_name(&config.license).context("invalid license identifier")?;
        let name = config.template()?.unwrap_or(match config.license.as_str() {
            "Apache-2.0" => "apache-2.0",
            "private" => "private",
            _ => "spdx",
        });
        validate_name(name).context("invalid header.template")?;
        let template_path = format!("templates/copyright-headers/{name}.txt");
        let text = standard_template("templates/copyright-headers", name)
            .with_context(|| format!("unknown header.template {name:?} ({template_path})"))?;
        let header = HeaderTemplate::new(
            resolve_parameters(text, &config.owner, config.minimum_year, &config.license)?,
            &config.license,
            config.minimum_year,
        )
        .with_context(|| template_path.clone())?;
        let mut evidence = format!(
            "{source}: {template_path}, owner={:?}, minimum_year={}, license={}",
            config.owner, config.minimum_year, config.license
        );
        if let Some(reason) = &config.reason {
            evidence.push_str(&format!("; reason: {reason}"));
        }
        Ok(Self {
            header,
            config,
            evidence,
        })
    }

    /// Checks the complete file prefix against the selected header.
    ///
    /// # Parameters
    ///
    /// * `source` - Complete Rust source text.
    pub(crate) fn accepts(&self, source: &str) -> bool {
        self.header.accepts(source)
    }

    /// Returns the number of lines in the selected template.
    pub(crate) fn line_count(&self) -> usize {
        self.header.line_count()
    }

    /// Suggests a replacement while keeping date resolution at write time.
    ///
    /// # Parameters
    ///
    /// * `source` - Original source whose year may be retained.
    pub(crate) fn proposal(&self, source: &str) -> String {
        self.header.proposal(source)
    }

    /// Renders the selected project's complete LICENSE text.
    pub(crate) fn render_license(&self) -> Result<String> {
        let text = standard_template("templates/licenses", &self.config.license)
            .with_context(|| format!("no LICENSE template for license {:?}", self.config.license))?;
        let text = resolve_parameters(text, &self.config.owner, self.config.minimum_year, &self.config.license)?;
        render_year(&text, self.config.minimum_year, current_year())
    }

    /// Builds a safe replacement, keeping legitimate existing year values.
    ///
    /// # Parameters
    ///
    /// * `source` - Original Rust source text.
    /// * `year` - Calendar year to use for any new copyright line.
    pub(crate) fn repair(&self, source: &str, year: u16) -> Result<Option<String>> {
        if self.accepts(source) {
            return Ok(None);
        }
        let body = copyright_body(source)?;
        let proposal = self.proposal(source);
        let header = render_year(&proposal, self.config.minimum_year, year)?;
        Ok(Some(replace_prefix(source, &header, body)))
    }

    /// Renders the header with fresh dates for an explicit migration.
    ///
    /// # Parameters
    ///
    /// * `year` - Calendar year to substitute in year placeholders.
    ///
    /// # Errors
    ///
    /// Returns an error if the year cannot be applied to the template.
    pub(crate) fn render_header(&self, year: u16) -> Result<String> {
        render_year(&self.proposal(""), self.config.minimum_year, year)
    }

    /// Replaces a known header or a recognizable conventional copyright block.
    ///
    /// # Parameters
    ///
    /// * `source` - Original Rust source.
    /// * `previous` - Policy active before migration.
    /// * `rendered` - Replacement header, or `None` to validate without
    ///   rewriting.
    ///
    /// # Errors
    ///
    /// Returns an error if the old header cannot be safely distinguished.
    pub(crate) fn migrate_source(
        &self,
        source: &str,
        previous: &Self,
        rendered: Option<&str>,
    ) -> Result<Option<String>> {
        let known = [self, previous]
            .into_iter()
            .filter(|policy| policy.accepts(source))
            .max_by_key(|policy| policy.line_count());
        let body = if let Some(policy) = known {
            let header_bytes = source
                .split_inclusive('\n')
                .take(policy.line_count())
                .map(str::len)
                .sum();
            &source[header_bytes..]
        } else if let Some(body) = legacy_block_body(source)? {
            body
        } else {
            copyright_body(source)?
        };
        require_unambiguous_body(body)?;
        Ok(rendered.map(|header| replace_prefix(source, header, body)))
    }
}

/// Finds the body following a conventional header of line comments.
///
/// # Parameters
///
/// * `source` - Original Rust source.
///
/// # Errors
///
/// Returns an error for a source with an ambiguous preamble.
fn copyright_body(source: &str) -> Result<&str> {
    if source.starts_with('\u{feff}') || (source.starts_with("#!") && !source.starts_with("#![")) {
        bail!("cannot safely insert a copyright header before a BOM or shebang");
    }
    let mut seen_copyright = false;
    let mut seen_license_id = false;
    let mut header_end = None;
    for (index, line) in source.lines().enumerate() {
        if line.trim().is_empty() {
            continue;
        }
        let Some(comment) = ordinary_comment(line) else {
            break;
        };
        if is_copyright_line(comment) && std::mem::replace(&mut seen_copyright, true)
            || comment.starts_with("SPDX-License-Identifier:") && std::mem::replace(&mut seen_license_id, true)
        {
            bail!("cannot safely replace a header with multiple copyright or SPDX notices");
        }
        if is_header_marker(comment) {
            header_end = Some(index);
        }
    }
    let body = if let Some(last_marker) = header_end.filter(|_| seen_copyright || seen_license_id) {
        let opening = source
            .lines()
            .next()
            .and_then(ordinary_comment)
            .filter(|line| is_separator(line));
        let mut bytes = 0;
        for (index, line) in source.split_inclusive('\n').enumerate() {
            let content = line.trim_end_matches(['\r', '\n']);
            let comment = ordinary_comment(content);
            if index > last_marker {
                if index == last_marker + 1 && comment.is_some() && comment == opening {
                    bytes += line.len();
                }
                break;
            }
            if !content.is_empty()
                && !comment.is_some_and(|value| {
                    value.is_empty() || is_header_marker(value) || index == 0 && is_separator(value)
                })
            {
                bail!("cannot safely distinguish the existing copyright header from adjacent text");
            }
            bytes += line.len();
        }
        &source[bytes..]
    } else {
        if source.trim_start().starts_with("/*") {
            bail!("cannot safely determine whether the leading block comment is a copyright header");
        }
        source
    };
    Ok(body)
}

/// Recognizes a standalone copyright block in an ordinary Rust block comment.
///
/// # Parameters
///
/// * `source` - Original Rust source.
///
/// # Returns
///
/// Returns the source after a recognized block, the original source for an
/// ordinary unrelated block comment, or `None` for another preamble type.
///
/// # Errors
///
/// Returns an error if a copyright block has unclear boundaries or content.
fn legacy_block_body(source: &str) -> Result<Option<&str>> {
    let Some(open) = source.trim_start().strip_prefix("/*") else {
        return Ok(None);
    };
    if is_doc_block(open) {
        return Ok(Some(source));
    }
    let (block, after) = split_block(open)?;
    let lines: Vec<_> = block
        .lines()
        .map(|line| line.trim().trim_start_matches('*').trim())
        .collect();
    let copyright = lines.iter().filter(|line| is_copyright_line(line)).count();
    let spdx = lines
        .iter()
        .filter(|line| line.starts_with("SPDX-License-Identifier:"))
        .count();
    if copyright == 0 && spdx == 0 {
        return Ok(Some(source));
    }
    if copyright > 1
        || spdx > 1
        || block.contains("/*")
        || lines
            .iter()
            .any(|line| !line.is_empty() && !is_header_marker(line) && !is_separator(line))
    {
        bail!("cannot safely distinguish the existing copyright block from adjacent text");
    }
    let body = after
        .strip_prefix("\r\n")
        .or_else(|| after.strip_prefix('\n'))
        .unwrap_or(after);
    Ok(Some(body))
}

/// Rejects a second notice in the remaining leading ordinary comments.
///
/// # Parameters
///
/// * `body` - Rust source below a potential header.
///
/// # Errors
///
/// Returns an error for another copyright or SPDX notice before the code.
fn require_unambiguous_body(mut body: &str) -> Result<()> {
    loop {
        let leading = body.trim_start();
        if let Some(comment) = leading.lines().next().and_then(ordinary_comment) {
            if is_copyright_line(comment) || comment.starts_with("SPDX-License-Identifier:") {
                bail!("another copyright or SPDX notice follows the header");
            }
            body = leading.split_once('\n').map_or("", |(_, rest)| rest);
            continue;
        }
        let Some(open) = leading.strip_prefix("/*").filter(|text| !is_doc_block(text)) else {
            return Ok(());
        };
        let (block, remaining) = split_block(open)?;
        if block
            .lines()
            .map(|line| line.trim().trim_start_matches('*').trim())
            .any(|line| is_copyright_line(line) || line.starts_with("SPDX-License-Identifier:"))
        {
            bail!("another copyright or SPDX notice follows the header");
        }
        body = remaining;
    }
}

/// Identifies a Rust documentation block from the text after its opening `/*`.
///
/// # Parameters
///
/// * `open` - Text after the first opening delimiter.
fn is_doc_block(open: &str) -> bool {
    open.starts_with('!') || open.starts_with('*') && !open.starts_with("**") && !open.starts_with("*/")
}

/// Splits an ordinary Rust block comment, including nested comments.
///
/// # Parameters
///
/// * `open` - Text after the first opening delimiter.
///
/// # Errors
///
/// Returns an error if the comment is unterminated.
fn split_block(open: &str) -> Result<(&str, &str)> {
    let mut rest = open;
    let mut depth = 1;
    while let Some(offset) = rest
        .as_bytes()
        .windows(2)
        .position(|pair| matches!(pair, b"/*" | b"*/"))
    {
        if &rest.as_bytes()[offset..offset + 2] == b"/*" {
            depth += 1;
        } else {
            depth -= 1;
            if depth == 0 {
                let closing = open.len() - rest.len() + offset;
                return Ok((&open[..closing], &rest[offset + 2..]));
            }
        }
        rest = &rest[offset + 2..];
    }
    bail!("unterminated leading block comment");
}

/// Joins a rendered header to the original body, preserving newline style.
///
/// # Parameters
///
/// * `source` - Original Rust source used to identify line endings.
/// * `header` - Rendered copyright header.
/// * `body` - Unchanged Rust source below the header.
fn replace_prefix(source: &str, header: &str, body: &str) -> String {
    if source.split_once('\n').is_some_and(|(first, _)| first.ends_with('\r')) {
        header.replace('\n', "\r\n") + body
    } else {
        let mut result = String::with_capacity(header.len() + body.len());
        result.push_str(header);
        result.push_str(body);
        result
    }
}

/// Restricts names to flat template identifiers.
///
/// # Parameters
///
/// * `name` - Flat template identifier or license name.
fn validate_name(name: &str) -> Result<()> {
    if !name.starts_with(|first: char| first.is_ascii_alphanumeric())
        || !name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_'))
    {
        bail!("expected a template name, got {name:?}");
    }
    Ok(())
}

/// Returns the current UTC calendar year for explicit write operations.
pub(crate) fn current_year() -> u16 {
    u16::try_from(time::OffsetDateTime::now_utc().year()).unwrap_or_default()
}

/// Recognizes conventional identifying lines in a copyright comment.
///
/// # Parameters
///
/// * `comment` - Trimmed text of an ordinary line comment.
fn is_header_marker(comment: &str) -> bool {
    is_copyright_line(comment)
        || comment.starts_with("SPDX-License-Identifier:")
        || comment.starts_with("Licensed under the ")
        || comment == "All rights reserved."
}

/// Identifies a conventional copyright attribution.
///
/// # Parameters
///
/// * `comment` - Trimmed text of an ordinary line comment.
fn is_copyright_line(comment: &str) -> bool {
    comment.strip_prefix("Copyright ").is_some_and(|notice| {
        notice.starts_with("(c) ")
            || notice.starts_with("(C) ")
            || notice.starts_with("© ")
            || notice.starts_with(|first: char| first.is_ascii_digit())
    })
}

/// Recognizes a banner divider.
///
/// # Parameters
///
/// * `comment` - Trimmed text of an ordinary line comment.
fn is_separator(comment: &str) -> bool {
    comment.len() >= 3 && comment.bytes().all(|byte| matches!(byte, b'=' | b'-' | b'*'))
}
