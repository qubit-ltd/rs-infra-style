// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Operations exposed by the command-line interface.

use clap::Subcommand;

/// Operations exposed by the command-line interface.
#[derive(Debug, Subcommand)]
pub(crate) enum Command {
    /// Check formatting and style rules.
    Check,
    /// Analyze an exact source list without formatting or building.
    Analyze {
        /// JSON array of project-relative Rust source paths.
        #[arg(long)]
        files_from: std::path::PathBuf,
        /// Immutable standard snapshot to validate against the compiled
        /// authority.
        #[arg(long, alias = "rules-directory")]
        standards: Option<std::path::PathBuf>,
        /// Also check repository README structure in separate report fields.
        #[arg(long)]
        repository_readme: bool,
    },
    /// Check copyright headers or write the project license.
    Copyright {
        /// Check copyright headers in selected Rust sources.
        ///
        /// Use `fix --headers` for safe repairs. Accepted copyright years are
        /// retained per file. Where a new year is required, it is resolved at
        /// write time.
        #[arg(long, conflicts_with = "write_license", required_unless_present = "write_license")]
        check_headers: bool,
        /// Verify the immutable standard snapshot used for header checking.
        #[arg(long, requires = "check_headers")]
        standards: Option<std::path::PathBuf>,
        /// Write the configured license template to the project root.
        #[arg(long)]
        write_license: bool,
        /// Replace an existing LICENSE whose contents differ from the template.
        #[arg(long, requires = "write_license")]
        replace: bool,
    },
    /// Migrate tracked and unignored Rust files under --project to a named
    /// copyright header.
    MigrateCopyright {
        /// Name of a bundled Rust copyright header template.
        #[arg(long)]
        template: String,
        /// Override the current copyright holder.
        #[arg(long)]
        owner: Option<String>,
        /// Override the current copyright start year.
        #[arg(long)]
        minimum_year: Option<u16>,
        /// Override the current SPDX identifier or private policy.
        #[arg(long)]
        license: Option<String>,
        /// Render all headers with this year instead of the current UTC year.
        #[arg(long)]
        year: Option<u16>,
        /// List planned edits without writing any files.
        #[arg(long)]
        dry_run: bool,
    },
    /// Format the project and validate style rules.
    Fix {
        /// Print the formatting command without changing files.
        #[arg(long)]
        dry_run: bool,
        /// Apply safe copyright header corrections before formatting.
        #[arg(long)]
        headers: bool,
    },
}
