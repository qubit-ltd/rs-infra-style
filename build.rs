// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Embeds the style documents and templates from the analyzer's source tree.

use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::io;
use std::path::Path;
use std::path::PathBuf;

use walkdir::WalkDir;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut files = BTreeMap::new();
    for (directory, snapshot_prefix) in [("doc/style-standard", ""), ("templates", "templates/")] {
        println!("cargo:rerun-if-changed={directory}");
        let root = Path::new(directory);
        if !fs::symlink_metadata(root)?.is_dir() {
            return Err(io::Error::other(format!("style snapshot source must be a directory: {directory}")).into());
        }
        for entry in WalkDir::new(root).follow_links(false) {
            let entry = entry?;
            if entry.file_type().is_dir() {
                continue;
            }
            if !entry.file_type().is_file() {
                return Err(
                    io::Error::other(format!("invalid entry in style snapshot: {}", entry.path().display())).into(),
                );
            }
            let relative = entry.path().strip_prefix(root)?;
            let name = relative
                .to_str()
                .ok_or_else(|| io::Error::other("style snapshot path must be UTF-8"))?
                .replace(std::path::MAIN_SEPARATOR, "/");
            let snapshot_name = format!("{snapshot_prefix}{name}");
            let source_path = format!("/{directory}/{name}");
            if files.insert(snapshot_name.clone(), source_path).is_some() {
                return Err(io::Error::other(format!("duplicate style snapshot entry: {snapshot_name}")).into());
            }
        }
    }

    let mut source = String::from("&[\n");
    for (name, path) in files {
        source.push_str(&format!(
            "    ({name:?}, include_bytes!(concat!(env!(\"CARGO_MANIFEST_DIR\"), {path:?}))),\n"
        ));
    }
    source.push_str("]\n");

    let output = PathBuf::from(env::var("OUT_DIR")?).join("style-standard.rs");
    fs::write(output, source)?;
    Ok(())
}
