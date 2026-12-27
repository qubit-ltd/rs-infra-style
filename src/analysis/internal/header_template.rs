// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Deterministic matching and rendering for versioned copyright templates.

use anyhow::Result;
use anyhow::bail;
use regex::Regex;

/// A copyright header with resolved project parameters and parsed line
/// patterns.
pub(super) struct HeaderTemplate {
    /// Template lines after resolving project parameters.
    text: String,
    /// A full-line matcher for each template line.
    lines: Vec<Regex>,
    /// Earliest year this project accepts.
    minimum_year: u16,
}

const TODAY: &str = "{{today.year}}";
const YEARS: &str = "{{header.years}}";

impl HeaderTemplate {
    /// Validates the header and compiles its line patterns.
    ///
    /// # Parameters
    ///
    /// * `text` - Header text with fixed project fields resolved.
    /// * `license` - Configured license identifier.
    /// * `minimum_year` - Earliest year accepted by the matchers.
    pub(super) fn new(text: String, license: &str, minimum_year: u16) -> Result<Self> {
        let comments = text.lines().map(ordinary_comment).collect::<Option<Vec<_>>>();
        let Some(comments) = comments.filter(|comments| !comments.is_empty()) else {
            bail!("Rust header template must consist of ordinary // comment lines");
        };
        let identifiers: Vec<_> = comments
            .iter()
            .filter_map(|line| line.strip_prefix("SPDX-License-Identifier:").map(str::trim))
            .collect();
        if (license == "private" && !identifiers.is_empty())
            || (license != "private" && identifiers.as_slice() != [license])
        {
            bail!("template SPDX declaration is incompatible with license {license:?}");
        }
        let lines = text
            .lines()
            .map(|line| {
                let pattern = regex::escape(line)
                    .replace(&regex::escape(TODAY), "([0-9]{4})")
                    .replace(&regex::escape(YEARS), "([0-9]{4}(?: - [0-9]{4})?)");
                Regex::new(&format!(r"\A{pattern}\z"))
            })
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Self {
            text,
            lines,
            minimum_year,
        })
    }

    /// Returns the number of lines consumed by a conforming header.
    pub(super) fn line_count(&self) -> usize {
        self.lines.len()
    }

    /// Matches the file prefix independently of the current date.
    ///
    /// # Parameters
    ///
    /// * `source` - Complete Rust source text.
    pub(super) fn accepts(&self, source: &str) -> bool {
        let mut lines = source.lines();
        self.lines
            .iter()
            .all(|pattern| lines.next().is_some_and(|line| self.line_matches(pattern, line)))
    }

    /// Preserves identifiable valid lines when repairing an existing header.
    ///
    /// # Parameters
    ///
    /// * `source` - Original source whose year may be retained.
    pub(super) fn proposal(&self, source: &str) -> String {
        let comment_lines = source
            .lines()
            .take_while(|line| line.trim().is_empty() || ordinary_comment(line).is_some())
            .filter_map(ordinary_comment)
            .collect::<Vec<_>>();
        let mut rendered = String::new();
        for (template_line, pattern) in self.text.lines().zip(&self.lines) {
            let preserved = if pattern.captures_len() > 1 {
                ordinary_comment(template_line).and_then(|text| {
                    let comment = template_line.strip_prefix("//")?;
                    let indentation = comment.len() - comment.trim_start().len();
                    let prefix = &template_line[..2 + indentation];
                    let mut candidates = comment_lines.iter().filter_map(|line| {
                        let mut candidate = format!("{prefix}{line}");
                        if self.line_matches(pattern, &candidate) {
                            return Some(candidate);
                        }
                        if text.ends_with('.') {
                            candidate.push('.');
                            if self.line_matches(pattern, &candidate) {
                                return Some(candidate);
                            }
                        }
                        None
                    });
                    let candidate = candidates.next();
                    candidate.filter(|_| candidates.next().is_none())
                })
            } else {
                None
            };
            rendered.push_str(preserved.as_deref().unwrap_or(template_line));
            rendered.push('\n');
        }
        rendered
    }

    /// Validates year captures against the policy after the literal match.
    ///
    /// # Parameters
    ///
    /// * `pattern` - Compiled pattern with optional year captures.
    /// * `line` - One source line without its terminator.
    fn line_matches(&self, pattern: &Regex, line: &str) -> bool {
        pattern.captures(line).is_some_and(|captures| {
            captures.iter().skip(1).flatten().all(|capture| {
                let captured = capture.as_str();
                let last = if let Some((first, last)) = captured.split_once(" - ") {
                    if first.parse::<u16>() != Ok(self.minimum_year) {
                        return false;
                    }
                    last
                } else {
                    captured
                };
                last.parse::<u16>().is_ok_and(|year| year >= self.minimum_year)
            })
        })
    }
}

/// Resolves fixed project parameters and validates placeholder names.
///
/// # Parameters
///
/// * `text` - Raw copyright or LICENSE template.
/// * `owner` - Project copyright holder.
/// * `minimum_year` - Project starting year.
/// * `license` - Configured license identifier.
pub(super) fn resolve_parameters(text: &str, owner: &str, minimum_year: u16, license: &str) -> Result<String> {
    let mut resolved = String::new();
    let mut rest = text;
    while let Some((prefix, placeholder)) = rest.split_once("{{") {
        resolved.push_str(prefix);
        let Some((name, tail)) = placeholder.split_once("}}") else {
            bail!("unterminated copyright template placeholder");
        };
        match name {
            "today.year" => resolved.push_str(TODAY),
            "header.years" => resolved.push_str(YEARS),
            "header.owner" => resolved.push_str(owner),
            "header.minimum_year" => resolved.push_str(&minimum_year.to_string()),
            "header.spdx" if license != "private" => resolved.push_str(license),
            "header.spdx" => bail!("private copyright templates cannot use header.spdx"),
            _ => bail!("unknown copyright template placeholder {name:?}"),
        }
        rest = tail;
    }
    resolved.push_str(rest);
    Ok(resolved)
}

/// Replaces the write-time year tokens using the year at the point of writing.
///
/// # Parameters
///
/// * `text` - Template with fixed parameters already resolved.
/// * `minimum_year` - Project starting year.
/// * `year` - Calendar year at the time of writing.
pub(super) fn render_year(text: &str, minimum_year: u16, year: u16) -> Result<String> {
    if !text.contains(TODAY) && !text.contains(YEARS) {
        return Ok(text.to_owned());
    }
    if !(minimum_year..=9999).contains(&year) {
        bail!("copyright render year {year} must be a four-digit year at or after {minimum_year}");
    }
    let years = if year == minimum_year {
        year.to_string()
    } else {
        format!("{minimum_year} - {year}")
    };
    Ok(text.replace(TODAY, &year.to_string()).replace(YEARS, &years))
}

/// Returns the content of an ordinary line comment.
///
/// # Parameters
///
/// * `line` - Source line without its terminator.
pub(super) fn ordinary_comment(line: &str) -> Option<&str> {
    line.strip_prefix("//")
        .filter(|comment| !comment.starts_with(['/', '!']))
        .map(str::trim)
}
