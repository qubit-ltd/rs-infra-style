// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
use std::fs;
use std::path::Path;
use std::process::Command;

use tempfile::tempdir;

const RUST_HEADER: &str = concat!(
    "// =============================================================================\n",
    "//    Copyright (c) 2025 - 2026 Haixing Hu.\n",
    "//\n",
    "//    SPDX-License-Identifier: Apache-2.0\n",
    "//\n",
    "//    Licensed under the Apache License, Version 2.0.\n",
    "// =============================================================================\n",
);

fn configured_nightly_toolchain() -> String {
    let defaults: toml::Value = toml::from_str(include_str!("../.infra/tools/defaults.toml")).expect("tool defaults");
    defaults["nightly_toolchain"]
        .as_str()
        .expect("nightly toolchain default")
        .to_owned()
}

fn configured_tool_defaults() -> &'static str {
    include_str!("../.infra/tools/defaults.toml")
}

fn alternate_nightly_toolchain() -> String {
    format!("{}-override", configured_nightly_toolchain())
}

/// Installs the project's rustfmt configuration for CLI fixtures.
fn install_rustfmt(project: &Path, contents: &str) {
    let config = project.join(".infra/style/rustfmt.toml");
    fs::create_dir_all(config.parent().expect("configuration directory")).expect("create configuration directory");
    fs::write(config, contents).expect("formatter configuration");
}

/// Installs shared toolchain defaults at the selected compatibility path.
fn install_defaults(project: &Path, path: &str, contents: &str) {
    let config = project.join(path);
    fs::create_dir_all(config.parent().expect("defaults directory")).expect("create defaults directory");
    fs::write(config, contents).expect("write defaults");
}

#[test]
fn test_fix_cli_forwards_explicit_style_directories() {
    let directory = tempdir().expect("temporary project");
    fs::create_dir_all(directory.path().join("src")).expect("source directory");
    fs::create_dir_all(directory.path().join("custom-src")).expect("custom source directory");
    fs::create_dir_all(directory.path().join("custom-tests")).expect("custom test directory");
    fs::write(
        directory.path().join("Cargo.toml"),
        "[package]\nname = \"cli-fixture\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("manifest");
    fs::write(directory.path().join("src/lib.rs"), "pub fn value() -> i32 { 1 }\n").expect("crate root");
    fs::write(directory.path().join("custom-src/wrong.rs"), "use std::*;\n").expect("custom source");
    install_rustfmt(directory.path(), "edition = \"2024\"\n");
    install_defaults(
        directory.path(),
        ".infra/tools/defaults.toml",
        configured_tool_defaults(),
    );

    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .args([
            "--project",
            directory.path().to_str().expect("project path"),
            "--source-dir",
            "custom-src",
            "--test-dir",
            "custom-tests",
            "fix",
        ])
        .output()
        .expect("run style CLI");

    assert!(!result.status.success(), "custom source violation must fail");
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.starts_with("❌ Rust style operation failed:"), "{stderr}");
    assert!(
        stderr.contains("custom-src/wrong.rs:1:") && stderr.contains("wildcard"),
        "{stderr}"
    );
}

/// Creates a dependency-free project for formatter subprocess tests.
fn formatter_project() -> tempfile::TempDir {
    let directory = tempdir().expect("temporary project");
    fs::create_dir(directory.path().join("src")).expect("source directory");
    fs::write(
        directory.path().join("Cargo.toml"),
        "[package]\nname = \"formatter-fixture\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("manifest");
    fs::write(
        directory.path().join("src/main.rs"),
        format!("{RUST_HEADER}/// Runs the formatter fixture.\nfn main() {{\n    let _value = 1;\n}}\n"),
    )
    .expect("source");
    install_rustfmt(directory.path(), "tab_spaces = 2\n");
    install_defaults(
        directory.path(),
        ".infra/tools/defaults.toml",
        configured_tool_defaults(),
    );
    directory
}

#[test]
fn test_formatter_uses_project_rustfmt_config() {
    let project = formatter_project();
    let config = project.path().join(".infra/style/rustfmt.toml");
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    let output = String::from_utf8_lossy(&result.stdout);
    assert!(output.contains("--config-path"), "{output}");
    assert!(
        output.contains(config.to_str().expect("configuration path")),
        "{output}"
    );
}

#[test]
fn test_formatter_rejects_missing_project_rustfmt_config() {
    let project = formatter_project();
    fs::remove_file(project.path().join(".infra/style/rustfmt.toml")).expect("remove formatter configuration fixture");
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(!result.status.success(), "missing configuration must fail");
    let error = String::from_utf8_lossy(&result.stderr);
    assert!(error.contains(".infra/style/rustfmt.toml"), "{error}");
}

#[test]
fn test_formatter_config_controls_fix_and_check() {
    let project = formatter_project();
    for (operation, success) in [("check", false), ("fix", true), ("check", true)] {
        let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
            .arg("--project")
            .arg(project.path())
            .arg(operation)
            .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
            .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
            .output()
            .expect("run formatter");
        assert_eq!(
            result.status.success(),
            success,
            "{operation}: {}",
            String::from_utf8_lossy(&result.stderr)
        );
        if operation == "fix" {
            assert!(
                String::from_utf8_lossy(&result.stdout).contains("✅ Rust style operation completed successfully."),
                "{}",
                String::from_utf8_lossy(&result.stdout)
            );
        } else if success {
            assert!(
                String::from_utf8_lossy(&result.stdout)
                    .contains("Rust mechanical style checks passed; semantic review remains separate."),
                "{}",
                String::from_utf8_lossy(&result.stdout)
            );
        } else {
            assert!(
                String::from_utf8_lossy(&result.stderr).starts_with("❌ Rust style operation failed:"),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
        }
    }
    assert_eq!(
        fs::read_to_string(project.path().join("src/main.rs")).expect("formatted source"),
        format!("{RUST_HEADER}/// Runs the formatter fixture.\nfn main() {{\n  let _value = 1;\n}}\n")
    );
}

#[test]
fn test_formatter_targets_only_the_selected_workspace_member() {
    let workspace = formatter_project();
    let root = workspace.path().canonicalize().expect("workspace path");
    let member = root.join("member");
    fs::create_dir_all(member.join("src")).expect("member source directory");
    let manifest = root.join("Cargo.toml");
    let root_package = fs::read_to_string(&manifest).expect("root package manifest");
    fs::write(
        &manifest,
        format!("{root_package}\n[workspace]\nmembers = [\"member\"]\n"),
    )
    .expect("workspace manifest");
    fs::write(
        member.join("Cargo.toml"),
        "[package]\nname = \"selected-member\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("member manifest");
    let root_source = root.join("src/main.rs");
    let original = fs::read_to_string(&root_source).expect("root source");
    let member_source = member.join("src/main.rs");
    fs::write(&member_source, &original).expect("member source");
    install_rustfmt(&member, "tab_spaces = 2\n");
    install_defaults(&member, ".infra/tools/defaults.toml", configured_tool_defaults());

    for (project, operation) in [(&member, "fix"), (&member, "check"), (&root, "fix")] {
        let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
            .arg("--project")
            .arg(project)
            .arg(operation)
            .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
            .output()
            .expect("run formatter");
        assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));

        let formatted = original.replace("    let", "  let");
        assert_eq!(fs::read_to_string(&member_source).expect("member source"), formatted);
        let expected = if project == &root { &formatted } else { &original };
        assert_eq!(fs::read_to_string(&root_source).expect("root source"), *expected);
    }
}

#[cfg(unix)]
#[test]
fn test_formatter_forwards_toolchain_and_config_for_both_modes() {
    use std::os::unix::fs::PermissionsExt;

    let project = formatter_project();
    let bin = project.path().join("bin");
    fs::create_dir(&bin).expect("fake cargo directory");
    let cargo = bin.join("cargo");
    // Stop after recording the formatter invocation; provide workspace metadata
    // below.
    fs::write(
        &cargo,
        "#!/bin/sh\nif [ \"$1\" = metadata ]; then printf '{\"workspace_root\":\"%s\",\"packages\":[{\"name\":\"formatter-fixture\"},{\"name\":\"second-member\"}]}\\n' \"$PWD\"; exit 0; fi\nprintf '%s\\n' \"$@\" > \"$FMT_ARGUMENTS\"\nexit 42\n",
    )
    .expect("fake cargo");
    fs::set_permissions(&cargo, fs::Permissions::from_mode(0o755)).expect("executable cargo");
    let output_path = project.path().join("arguments");
    let manifest_path = project.path().join("Cargo.toml");
    let config = project.path().join(".infra/style/rustfmt.toml");
    for toolchain in [false, true] {
        for operation in ["check", "fix"] {
            let mut command = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"));
            command
                .arg("--project")
                .arg(project.path())
                .arg(operation)
                .env("PATH", &bin)
                .env("FMT_ARGUMENTS", &output_path)
                .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
                .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG");
            let mut expected = Vec::new();
            let configured_toolchain = configured_nightly_toolchain();
            expected.push(format!("+{configured_toolchain}"));
            if toolchain {
                command.env("RS_INFRA_STYLE_TOOLCHAIN", &configured_toolchain);
            }
            expected.extend(["fmt", "--manifest-path"].map(str::to_owned));
            expected.push(manifest_path.display().to_string());
            expected.extend(["--package", "formatter-fixture", "--package", "second-member"].map(str::to_owned));
            expected.push("--".to_owned());
            if operation == "check" {
                expected.push("--check".to_owned());
            }
            expected.extend(["--config-path".to_owned(), config.display().to_string()]);
            let result = command.output().expect("run formatter");
            assert!(!result.status.success(), "formatter failure must propagate");
            assert_eq!(
                fs::read_to_string(&output_path).expect("recorded arguments"),
                format!("{}\n", expected.join("\n"))
            );
        }
    }
}

#[cfg(unix)]
#[test]
fn test_formatter_uses_project_toolchain_defaults_and_override() {
    use std::os::unix::fs::PermissionsExt;

    let project = formatter_project();
    install_defaults(project.path(), ".infra/tools/defaults.toml", configured_tool_defaults());
    install_defaults(
        project.path(),
        ".infra/ci/defaults.toml",
        &format!("nightly_toolchain = {:?}\n", alternate_nightly_toolchain()),
    );
    let bin = project.path().join("bin");
    fs::create_dir(&bin).expect("fake cargo directory");
    let cargo = bin.join("cargo");
    fs::write(
        &cargo,
        r#"#!/bin/sh
if [ "$1" = metadata ]; then printf '{"workspace_root":"%s","packages":[{"name":"formatter-fixture"}]}\n' "$PWD/../${PWD##*/}"; exit 0; fi
printf 'BEGIN\n' >> "$FMT_ARGUMENTS"
printf '%s\n' "$@" >> "$FMT_ARGUMENTS"
printf 'END\n' >> "$FMT_ARGUMENTS"
exit 0
"#,
    )
    .expect("fake cargo");
    fs::set_permissions(&cargo, fs::Permissions::from_mode(0o755)).expect("executable cargo");
    let output_path = project.path().join("arguments");
    let manifest_path = project.path().join("Cargo.toml");
    let fuzz_manifest = project.path().join("fuzz/Cargo.toml");
    fs::create_dir_all(fuzz_manifest.parent().expect("fuzz directory")).expect("create fuzz directory");
    fs::write(
        &fuzz_manifest,
        "[package]\nname = \"fuzz-fixture\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("fuzz manifest");
    let config = project.path().join(".infra/style/rustfmt.toml");

    let configured_toolchain = configured_nightly_toolchain();
    let override_toolchain = alternate_nightly_toolchain();
    for (override_toolchain, expected_toolchain) in [
        (None, format!("+{configured_toolchain}")),
        (Some(override_toolchain.as_str()), format!("+{override_toolchain}")),
    ] {
        if output_path.exists() {
            fs::remove_file(&output_path).expect("clear prior arguments");
        }
        let mut command = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"));
        command
            .arg("--project")
            .arg(project.path())
            .args(["check"])
            .env("PATH", &bin)
            .env("FMT_ARGUMENTS", &output_path)
            .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG");
        if let Some(toolchain) = override_toolchain {
            command.env("RS_INFRA_STYLE_TOOLCHAIN", toolchain);
        } else {
            command.env_remove("RS_INFRA_STYLE_TOOLCHAIN");
        }
        let result = command.output().expect("run formatter");
        // This isolated PATH deliberately supplies Cargo only. The formatting
        // invocations still run, while the Analyzer must report missing rustup.
        assert_eq!(
            result.status.code(),
            Some(2),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert!(String::from_utf8_lossy(&result.stderr).contains("cannot execute configured rustfmt"));
        let args = |manifest: &Path, package: Option<&str>| {
            let mut arguments = vec![expected_toolchain.to_owned(), "fmt".to_owned()];
            arguments.extend(["--manifest-path".to_owned(), manifest.display().to_string()]);
            if let Some(package) = package {
                arguments.extend(["--package".to_owned(), package.to_owned()]);
            }
            arguments.extend([
                "--".to_owned(),
                "--check".to_owned(),
                "--config-path".to_owned(),
                config.display().to_string(),
            ]);
            format!("BEGIN\n{}\nEND\n", arguments.join("\n"))
        };
        assert_eq!(
            fs::read_to_string(&output_path).expect("recorded arguments"),
            format!(
                "{}{}",
                args(&manifest_path, Some("formatter-fixture")),
                args(&fuzz_manifest, None)
            )
        );
    }
}

#[test]
fn test_formatter_rejects_legacy_defaults_after_migration() {
    let project = formatter_project();
    fs::remove_file(project.path().join(".infra/tools/defaults.toml")).expect("remove new defaults fixture");
    install_defaults(
        project.path(),
        ".infra/ci/defaults.toml",
        "nightly_toolchain = \"legacy-value\"\n",
    );
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(!result.status.success(), "legacy defaults must not be used");
    let error = String::from_utf8_lossy(&result.stderr);
    assert!(error.contains(".infra/tools/defaults.toml"), "{error}");
    assert!(error.contains("update-infra.sh"), "{error}");
}

#[test]
fn test_formatter_rejects_malformed_new_defaults_without_legacy_fallback() {
    let project = formatter_project();
    install_defaults(
        project.path(),
        ".infra/tools/defaults.toml",
        "nightly_toolchain = [not valid\n",
    );
    install_defaults(
        project.path(),
        ".infra/ci/defaults.toml",
        "nightly_toolchain = \"legacy-value\"\n",
    );
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(!result.status.success(), "malformed defaults must fail");
    let error = String::from_utf8_lossy(&result.stderr);
    assert!(error.contains(".infra/tools/defaults.toml"), "{error}");
}

#[test]
fn test_formatter_toolchain_override_skips_malformed_defaults() {
    let project = formatter_project();
    let override_toolchain = alternate_nightly_toolchain();
    install_defaults(
        project.path(),
        ".infra/tools/defaults.toml",
        "nightly_toolchain = [not valid\n",
    );
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env("RS_INFRA_STYLE_TOOLCHAIN", &override_toolchain)
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    assert!(
        String::from_utf8_lossy(&result.stdout).contains(&format!("cargo +{override_toolchain} fmt")),
        "{}",
        String::from_utf8_lossy(&result.stdout)
    );
}

#[test]
fn test_formatter_requires_defaults_when_no_override_is_set() {
    let project = formatter_project();
    let defaults = project.path().join(".infra/tools/defaults.toml");
    fs::remove_file(&defaults).expect("remove defaults fixture");
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(!result.status.success(), "missing defaults must fail");
    let error = String::from_utf8_lossy(&result.stderr);
    assert!(error.contains(".infra/tools/defaults.toml"), "{error}");
    assert!(error.contains("update-infra.sh"), "{error}");
}

#[test]
fn test_formatter_override_works_without_defaults() {
    let project = formatter_project();
    let override_toolchain = alternate_nightly_toolchain();
    fs::remove_file(project.path().join(".infra/tools/defaults.toml")).expect("remove defaults fixture");
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env("RS_INFRA_STYLE_TOOLCHAIN", &override_toolchain)
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("run formatter dry run");
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    assert!(
        String::from_utf8_lossy(&result.stdout).contains(&format!("cargo +{override_toolchain} fmt")),
        "{}",
        String::from_utf8_lossy(&result.stdout)
    );
}

#[test]
fn test_formatter_dry_run_shows_workspace_package_contract() {
    let project = formatter_project();
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--dry-run"])
        .env("RS_INFRA_STYLE_TOOLCHAIN", configured_nightly_toolchain())
        .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
        .output()
        .expect("dry run");
    assert!(result.status.success(), "dry run must not invoke cargo fmt");
    assert_eq!(
        String::from_utf8(result.stdout).expect("command text"),
        format!(
            concat!(
                "cargo +{} fmt --manifest-path {}/Cargo.toml --package formatter-fixture ",
                "-- --config-path {}/.infra/style/rustfmt.toml\n",
                "✅ Rust style operation completed successfully.\n",
            ),
            configured_nightly_toolchain(),
            project.path().display(),
            project.path().display()
        )
    );
}

#[test]
fn test_legacy_style_rules_are_reported() {
    let project = tempdir().expect("temporary project");
    fs::write(
        project.path().join("Cargo.toml"),
        "[package]\nname = \"legacy-style-fixture\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("manifest");
    fs::create_dir_all(project.path().join("src")).expect("source directory");
    fs::create_dir_all(project.path().join("tests/support")).expect("test directory");
    fs::write(project.path().join("src/lib.rs"), "pub mod wrong;\n").expect("crate root");
    fs::write(
        project.path().join("src/wrong.rs"),
        "use std::*;\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn works() {}\n}\n",
    )
    .expect("inline test source");
    fs::write(project.path().join("tests/support/helpers.rs"), "fn helper() {}\n").expect("support test");
    install_rustfmt(project.path(), "edition = \"2024\"\n");
    install_defaults(project.path(), ".infra/tools/defaults.toml", configured_tool_defaults());

    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .args([
            "--project",
            project.path().to_str().expect("project path"),
            "--source-dir",
            "src",
            "--test-dir",
            "tests",
            "check",
        ])
        .env("STYLE_ENFORCE_INLINE_TESTS", "1")
        .output()
        .expect("run style checker");

    let stderr = String::from_utf8_lossy(&result.stdout);
    assert!(!result.status.success(), "wildcard import rule must fail");
    assert!(stderr.contains("Rust mechanical style checks failed with"), "{stderr}");
    assert!(stderr.contains("wildcard"), "{stderr}");
    assert!(!stderr.contains("inline test attributes are not allowed"), "{stderr}");
}

#[test]
fn test_source_test_pair_rule_is_opt_in_like_legacy_rs_ci() {
    let project = tempdir().expect("temporary project");
    fs::write(
        project.path().join("Cargo.toml"),
        "[package]\nname = \"pair-fixture\"\nversion = \"0.1.0\"\nedition = \"2024\"\n",
    )
    .expect("manifest");
    fs::create_dir_all(project.path().join("src")).expect("source directory");
    fs::create_dir_all(project.path().join("tests")).expect("test directory");
    fs::write(
        project.path().join("src/lib.rs"),
        format!("{RUST_HEADER}//! Pairing fixture.\n\n/// Exposes the paired widget.\npub mod widget;\n"),
    )
    .expect("crate root");
    fs::write(
        project.path().join("src/widget.rs"),
        format!("{RUST_HEADER}/// Represents the value requiring a paired test.\npub struct Widget;\n"),
    )
    .expect("source file");
    install_rustfmt(project.path(), "edition = \"2024\"\n");
    install_defaults(project.path(), ".infra/tools/defaults.toml", configured_tool_defaults());

    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .args(["--project", project.path().to_str().expect("project path"), "check"])
        .env("STYLE_ENFORCE_SOURCE_TEST_PAIRS", "1")
        .output()
        .expect("run style checker");

    let stdout = String::from_utf8_lossy(&result.stdout);
    assert!(
        !result.status.success(),
        "missing source test pair must fail when enabled"
    );
    assert!(
        stdout.contains("missing corresponding test file 'tests/widget_tests.rs'"),
        "{stdout}"
    );
}

fn run_copyright(project: &Path, arguments: &[&str]) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project)
        .args(["--format", "json", "copyright"])
        .args(arguments)
        .output()
        .expect("run copyright command")
}

#[test]
fn test_copyright_check_headers_uses_the_diagnostic_array_contract() {
    let project = tempdir().expect("temporary project");
    fs::create_dir(project.path().join("src")).expect("source directory");
    let source = project.path().join("src/lib.rs");
    fs::write(&source, "broken Rust syntax {\n").expect("source with missing header");

    let result = run_copyright(project.path(), &["--check-headers"]);
    assert_eq!(
        result.status.code(),
        Some(1),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let diagnostics: Vec<serde_json::Value> = serde_json::from_slice(&result.stdout).expect("diagnostic array");
    assert_eq!(diagnostics.len(), 1);
    assert_eq!(diagnostics[0]["code"], "DOC-001");
    assert_eq!(diagnostics[0]["path"], "src/lib.rs");

    fs::write(&source, format!("{RUST_HEADER}broken Rust syntax {{\n")).expect("source with accepted header");
    let result = run_copyright(project.path(), &["--check-headers"]);
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let diagnostics: Vec<serde_json::Value> = serde_json::from_slice(&result.stdout).expect("diagnostic array");
    assert!(diagnostics.is_empty());
}

#[test]
fn test_copyright_check_headers_reports_invalid_configuration_as_an_error() {
    let project = tempdir().expect("temporary project");
    install_defaults(project.path(), ".infra/style/copyright.toml", "format = [invalid\n");

    let result = run_copyright(project.path(), &["--check-headers"]);
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.contains("copyright.toml"), "{stderr}");
    let diagnostics: Vec<serde_json::Value> = serde_json::from_slice(&result.stdout).expect("diagnostic array");
    assert_eq!(diagnostics[0]["code"], "CHECK-ERROR");
}

#[test]
fn test_copyright_write_license_preserves_different_content_without_replace() {
    let project = tempdir().expect("temporary project");
    install_defaults(
        project.path(),
        ".infra/style/copyright.toml",
        "format = 1\nowner = \"Example Team\"\nminimum_year = 2024\nlicense = \"MIT\"\n",
    );
    let license = project.path().join("LICENSE");
    fs::write(&license, "custom license\n").expect("existing license");

    let result = run_copyright(project.path(), &["--write-license"]);
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.contains("--replace"), "{stderr}");
    assert_eq!(
        fs::read_to_string(&license).expect("unchanged license"),
        "custom license\n"
    );

    let result = run_copyright(project.path(), &["--write-license", "--replace"]);
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let rendered = fs::read_to_string(&license).expect("rendered license");
    let year = rendered
        .strip_prefix("MIT License\n\nCopyright (c) ")
        .and_then(|text| text.split_once(" Example Team\n"))
        .map(|(year, _)| year)
        .expect("rendered title and copyright attribution");
    assert!(
        year.len() == 4 && year.bytes().all(|byte| byte.is_ascii_digit()),
        "{year}"
    );

    let result = run_copyright(project.path(), &["--write-license"]);
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(fs::read_to_string(&license).expect("identical license"), rendered);
}

#[test]
fn test_copyright_write_license_creates_a_missing_license() {
    let project = tempdir().expect("temporary project");

    let result = run_copyright(project.path(), &["--write-license"]);
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let rendered = fs::read_to_string(project.path().join("LICENSE")).expect("rendered license");
    assert!(rendered.contains("Apache License"), "{rendered}");
}

#[test]
fn test_copyright_write_license_rejects_a_directory() {
    let project = tempdir().expect("temporary project");
    let license = project.path().join("LICENSE");
    fs::create_dir(&license).expect("directory at license path");

    let result = run_copyright(project.path(), &["--write-license", "--replace"]);
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.contains("regular file"), "{stderr}");
    assert!(license.is_dir());
}

#[cfg(unix)]
#[test]
fn test_copyright_write_license_rejects_a_symbolic_link() {
    use std::os::unix::fs::symlink;

    let project = tempdir().expect("temporary project");
    let license = project.path().join("LICENSE");
    let target = project.path().join("license-target");
    fs::write(&target, "target license\n").expect("license link target");
    symlink(&target, &license).expect("symlink at license path");

    let result = run_copyright(project.path(), &["--write-license", "--replace"]);
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.contains("symbolic link"), "{stderr}");
    assert!(license.is_symlink());
    assert_eq!(
        fs::read_to_string(target).expect("unchanged target"),
        "target license\n"
    );
}

#[test]
fn test_copyright_fix_headers_only_writes_during_a_real_fix() {
    #[cfg(unix)]
    use std::os::unix::fs::PermissionsExt;

    let project = formatter_project();
    let source = project.path().join("src/main.rs");
    let body = "/// Runs the formatter fixture.\nfn main() {\n    let _value = 1;\n}\n";
    fs::write(&source, body).expect("source with missing header");
    #[cfg(unix)]
    fs::set_permissions(&source, fs::Permissions::from_mode(0o750)).expect("set original source permissions");

    for arguments in [&["fix", "--headers", "--dry-run"][..], &["fix", "--headers"]] {
        let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
            .arg("--project")
            .arg(project.path())
            .args(arguments)
            .env_remove("RS_INFRA_STYLE_TOOLCHAIN")
            .env_remove("RS_INFRA_STYLE_RUSTFMT_CONFIG")
            .output()
            .expect("run header fix");
        assert_eq!(
            result.status.code(),
            Some(0),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let contents = fs::read_to_string(&source).expect("source after fix");
        if arguments.contains(&"--dry-run") {
            assert_eq!(contents, body);
        } else {
            assert!(contents.contains("SPDX-License-Identifier: Apache-2.0"), "{contents}");
            assert!(contents.contains("\n  let _value = 1;\n"), "{contents}");
        }
        assert!(!project.path().join("LICENSE").exists());
    }
    #[cfg(unix)]
    assert_eq!(
        fs::metadata(&source).expect("source metadata").permissions().mode() & 0o777,
        0o750
    );
}

#[test]
fn test_copyright_fix_headers_rejects_ambiguous_edits_before_writing() {
    let project = formatter_project();
    let missing = project.path().join("src/a.rs");
    let ambiguous = project.path().join("src/z.rs");
    let missing_source = "fn a() {}\n";
    let ambiguous_source = "// Keep this file comment.\n// Copyright 2025 Example Team\nfn z() {}\n";
    fs::write(&missing, missing_source).expect("source with missing header");
    fs::write(&ambiguous, ambiguous_source).expect("source with ambiguous header");

    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--headers"])
        .output()
        .expect("run header fix");

    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(
        stderr.contains("src/z.rs") && stderr.contains("cannot safely"),
        "{stderr}"
    );
    assert_eq!(fs::read_to_string(&missing).expect("original source"), missing_source);
    assert_eq!(
        fs::read_to_string(&ambiguous).expect("original source"),
        ambiguous_source
    );
}

#[test]
fn test_copyright_fix_keeps_the_year_and_adjacent_comments() {
    let project = formatter_project();
    let source = project.path().join("src/main.rs");
    let body = "// -----------\n// Copyright risks are discussed in policy P-42.\n/// Runs the formatter fixture.\nfn main() {}\n";
    let malformed = RUST_HEADER
        .replace("    Copyright (c) 2025 - 2026", " Copyright (c) 2025")
        .replace("Version 2.0.", "Version 2.0");
    fs::write(&source, format!("{malformed}{body}")).expect("source with a malformed header");

    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["fix", "--headers"])
        .output()
        .expect("run header fix");

    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let contents = fs::read_to_string(&source).expect("repaired header and source");
    assert_eq!(
        contents,
        format!("{}{body}", RUST_HEADER.replace("2025 - 2026", "2025"))
    );
}

#[test]
fn test_copyright_check_headers_rejects_a_mismatched_standard() {
    let project = formatter_project();
    let directory = tempfile::tempdir().expect("alternate standard directory");
    fs::write(directory.path().join("template.txt"), "// Alternate template.\n").expect("alternate standard");
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(project.path())
        .args(["copyright", "--check-headers", "--standards"])
        .arg(directory.path())
        .output()
        .expect("run standalone header check");
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(stderr.contains("standard snapshot is not supported"), "{stderr}");
}

#[test]
fn test_migrate_copyright_rewrites_the_repository_and_configuration() {
    let project = tempfile::tempdir().unwrap();
    let root = project.path();
    let git = Command::new("git").arg("init").arg("-q").arg(root).output().unwrap();
    assert!(git.status.success());
    fs::create_dir_all(root.join("tools")).unwrap();
    fs::create_dir_all(root.join("src")).unwrap();
    let source = root.join("src/lib.rs");
    let extra = root.join("tools/extra.rs");
    let body = "//! Original docs.\n\npub struct Example;\n";
    let original = format!("{RUST_HEADER}{body}");
    fs::write(&source, &original).unwrap();
    let extra_body = format!("// Licensed under the feature name in the metadata.\n{body}");
    fs::write(&extra, &extra_body).unwrap();
    fs::write(root.join(".gitignore"), "tools/\n").unwrap();
    assert!(
        Command::new("git")
            .arg("-C")
            .arg(root)
            .args(["add", "-f", "--", "tools/extra.rs"])
            .status()
            .unwrap()
            .success()
    );
    let config = root.join(".infra/style/copyright.toml");

    let run = |dry_run: bool| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"));
        command.arg("--project").arg(root).args([
            "migrate-copyright",
            "--template",
            "spdx-file-year",
            "--license",
            "MIT",
            "--owner",
            "Example Team",
            "--minimum-year",
            "2020",
            "--year",
            "2024",
        ]);
        if dry_run {
            command.arg("--dry-run");
        }
        let result = command.output().unwrap();
        assert_eq!(
            result.status.code(),
            Some(0),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        String::from_utf8(result.stdout).unwrap()
    };
    let preview = run(true);
    assert!(preview.contains("tools/extra.rs") && preview.contains(".infra/style/copyright.toml"));
    assert!(!config.exists());
    assert_eq!(fs::read_to_string(&source).unwrap(), original);

    run(false);
    let expected = format!("// Copyright (c) 2024 Example Team.\n// SPDX-License-Identifier: MIT\n{body}");
    assert_eq!(fs::read_to_string(&source).unwrap(), expected);
    assert_eq!(
        fs::read_to_string(&extra).unwrap(),
        format!("// Copyright (c) 2024 Example Team.\n// SPDX-License-Identifier: MIT\n{extra_body}")
    );
    let config: toml::Value = toml::from_str(&fs::read_to_string(config).unwrap()).unwrap();
    assert_eq!(config["header"]["template"].as_str(), Some("spdx-file-year"));
    assert_eq!(config["license"].as_str(), Some("MIT"));
    assert_eq!(config["owner"].as_str(), Some("Example Team"));
    assert_eq!(config["minimum_year"].as_integer(), Some(2020));
    assert!(run_copyright(root, &["--check-headers"]).status.success());
    assert!(run(false).contains("0 file(s)"));

    let conflicting = expected.replacen(
        "//! Original docs.",
        "// SPDX-License-Identifier: GPL-3.0-only\n//! Original docs.",
        1,
    );
    fs::write(&source, &conflicting).unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .arg("--project")
        .arg(root)
        .args(["migrate-copyright", "--template", "spdx-file-year"])
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(2));
    assert!(
        String::from_utf8(result.stderr)
            .unwrap()
            .contains("another copyright or SPDX notice")
    );
    assert_eq!(fs::read_to_string(source).unwrap(), conflicting);
}

#[test]
fn test_migrate_copyright_limits_edits_to_the_project_directory() {
    let repository = tempdir().expect("temporary repository");
    let root = repository.path();
    assert!(
        Command::new("git")
            .args(["init", "-q"])
            .arg(root)
            .status()
            .unwrap()
            .success()
    );

    let project = root.join("crate");
    let sibling = root.join("crate-other");
    fs::create_dir(&project).expect("project directory");
    fs::create_dir(&sibling).expect("sibling directory");
    let body = "fn main() {}\n";
    fs::write(root.join("root.rs"), body).expect("root source");
    fs::write(sibling.join("neighbor.rs"), body).expect("sibling source");
    fs::write(project.join("tracked.rs"), body).expect("tracked source");
    fs::write(project.join("untracked.rs"), body).expect("untracked source");
    assert!(
        Command::new("git")
            .arg("-C")
            .arg(root)
            .args(["add", "--", "root.rs", "crate-other/neighbor.rs", "crate/tracked.rs"])
            .status()
            .unwrap()
            .success()
    );
    let result = Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
        .current_dir(root)
        .args([
            "--project",
            "crate",
            "migrate-copyright",
            "--template",
            "spdx-file-year",
            "--year",
            "2026",
        ])
        .output()
        .expect("run migration");
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    for path in ["tracked.rs", "untracked.rs"] {
        let migrated = fs::read_to_string(project.join(path)).expect("migrated source");
        assert!(migrated.contains("SPDX-License-Identifier: Apache-2.0"), "{migrated}");
        assert!(migrated.ends_with(body), "{migrated}");
    }
    assert!(project.join(".infra/style/copyright.toml").is_file());
    assert!(!root.join(".infra/style/copyright.toml").exists());
    assert_eq!(fs::read_to_string(root.join("root.rs")).expect("root source"), body);
    assert_eq!(
        fs::read_to_string(sibling.join("neighbor.rs")).expect("sibling source"),
        body
    );
}

#[test]
fn test_migrate_copyright_preflights_legacy_migration_and_preserves_unrelated_comments() {
    let project = tempfile::tempdir().unwrap();
    let root = project.path();
    assert!(
        Command::new("git")
            .arg("init")
            .arg("-q")
            .arg(root)
            .status()
            .unwrap()
            .success()
    );
    fs::create_dir_all(root.join(".infra/style")).unwrap();
    let legacy = root.join(".infra/style/analysis.toml");
    let old_policy =
        "format = 1\n[header]\nowner = \"Legacy Team\"\nminimum_year = 2020\nreason = \"Existing identity\"\n";
    fs::write(&legacy, old_policy).unwrap();
    let source = root.join("script.rs");
    let ambiguous = root.join("z.rs");
    let body = "/* This describes the implementation. */\nfn main() {}\n";
    let old_header = "/*\n * Copyright (c) 2022 Legacy Team.\n * SPDX-License-Identifier: Apache-2.0\n */\n";
    fs::write(&source, format!("{old_header}{body}")).unwrap();
    let conflicting = "// Copyright (c) 2021 First owner.\n// Copyright (c) 2022 Second owner.\nfn main() {}\n";
    fs::write(&ambiguous, conflicting).unwrap();
    fs::write(root.join(".gitignore"), "ignored.rs\n").unwrap();
    fs::write(root.join("ignored.rs"), "fn main() {}\n").unwrap();

    let run = || {
        Command::new(env!("CARGO_BIN_EXE_rs-infra-style"))
            .arg("--project")
            .arg(root)
            .args([
                "migrate-copyright",
                "--template",
                "spdx",
                "--license",
                "MIT",
                "--year",
                "2024",
            ])
            .output()
            .unwrap()
    };
    let result = run();
    assert_eq!(result.status.code(), Some(2));
    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(
        stderr.contains("z.rs") && stderr.contains("multiple copyright"),
        "{stderr}"
    );
    assert_eq!(fs::read_to_string(&source).unwrap(), format!("{old_header}{body}"));
    assert_eq!(fs::read_to_string(&legacy).unwrap(), old_policy);
    assert!(!root.join(".infra/style/copyright.toml").exists());

    let second = "// Copyright (c) 2022 Second owner.\n// SPDX-License-Identifier: GPL-3.0-only\nfn main() {}\n";
    for prefix in [
        RUST_HEADER.replace("2025 - 2026 Haixing Hu", "2020 - 2022 Legacy Team"),
        old_header.to_owned(),
        "/* This describes the implementation. */\n".to_owned(),
    ] {
        fs::write(&ambiguous, format!("{prefix}{second}")).unwrap();
        let result = run();
        assert_eq!(result.status.code(), Some(2));
        let stderr = String::from_utf8(result.stderr).unwrap();
        assert!(stderr.contains("z.rs") && stderr.contains("copyright"), "{stderr}");
        assert_eq!(fs::read_to_string(&source).unwrap(), format!("{old_header}{body}"));
        assert_eq!(fs::read_to_string(&legacy).unwrap(), old_policy);
        assert!(!root.join(".infra/style/copyright.toml").exists());
    }

    fs::write(ambiguous, "fn main() {}\n").unwrap();
    let result = run();
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        fs::read_to_string(source).unwrap(),
        format!("// Copyright (c) 2020 - 2024 Legacy Team.\n// SPDX-License-Identifier: MIT\n{body}")
    );
    assert_eq!(fs::read_to_string(legacy).unwrap(), "format = 1\n");
    assert_eq!(fs::read_to_string(root.join("ignored.rs")).unwrap(), "fn main() {}\n");
    assert!(run_copyright(root, &["--check-headers"]).status.success());
}
