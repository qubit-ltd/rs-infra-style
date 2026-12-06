// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Embeds the complete style standard from the analyzer's source tree.

use std::env;
use std::fs;
use std::io;
use std::path::Path;
use std::path::PathBuf;

use walkdir::WalkDir;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let standard = Path::new("doc/style-standard");
    println!("cargo:rerun-if-changed={}", standard.display());

    let mut files = Vec::new();
    for entry in WalkDir::new(standard).follow_links(false) {
        let entry = entry?;
        if entry.file_type().is_dir() {
            continue;
        }
        if !entry.file_type().is_file() {
            return Err(
                io::Error::other(format!("invalid entry in style standard: {}", entry.path().display())).into(),
            );
        }
        let relative = entry.path().strip_prefix(standard)?;
        let name = relative
            .to_str()
            .ok_or_else(|| io::Error::other("style standard path must be UTF-8"))?
            .replace(std::path::MAIN_SEPARATOR, "/");
        files.push(name);
    }
    files.sort_unstable();

    let mut source = String::from("&[\n");
    for name in files {
        let path = format!("/doc/style-standard/{name}");
        source.push_str(&format!(
            "    ({name:?}, include_bytes!(concat!(env!(\"CARGO_MANIFEST_DIR\"), {path:?}))),\n"
        ));
    }
    source.push_str("]\n");

    let output = PathBuf::from(env::var("OUT_DIR")?).join("style-standard.rs");
    fs::write(output, source)?;
    Ok(())
}
