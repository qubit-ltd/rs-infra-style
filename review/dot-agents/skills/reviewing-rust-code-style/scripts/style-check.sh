#!/bin/bash
################################################################################
#
#    Copyright (c) 2026.
#    Haixing Hu, Qubit Co. Ltd.
#
#    All rights reserved.
#
################################################################################
#
# Rust project style checks that are not covered by rustfmt or Clippy.
#

set -euo pipefail

STYLE_SOURCE_DIR_EXPLICIT="${STYLE_SOURCE_DIR+x}"
STYLE_TEST_DIR_EXPLICIT="${STYLE_TEST_DIR+x}"
STYLE_SOURCE_DIR="${STYLE_SOURCE_DIR:-src}"
STYLE_TEST_DIR="${STYLE_TEST_DIR:-tests}"
STYLE_ENFORCE_INLINE_TESTS="${STYLE_ENFORCE_INLINE_TESTS:-0}"
STYLE_ENFORCE_TEST_FILE_NAMES="${STYLE_ENFORCE_TEST_FILE_NAMES:-1}"
STYLE_ENFORCE_TEST_REDIRECTS="${STYLE_ENFORCE_TEST_REDIRECTS:-1}"
STYLE_ENFORCE_PUBLIC_TYPE_FILES="${STYLE_ENFORCE_PUBLIC_TYPE_FILES:-1}"
STYLE_ENFORCE_EXPLICIT_IMPORTS="${STYLE_ENFORCE_EXPLICIT_IMPORTS:-1}"
STYLE_ENFORCE_AGGREGATION_FILES="${STYLE_ENFORCE_AGGREGATION_FILES:-1}"
STYLE_TYPE_VISIBILITY="${STYLE_TYPE_VISIBILITY:-all}"
STYLE_INCLUDE_TYPE_ALIASES="${STYLE_INCLUDE_TYPE_ALIASES:-0}"
STYLE_EXTRA_EXCLUDE_REGEX="${STYLE_EXTRA_EXCLUDE_REGEX:-}"
STYLE_ALLOWLIST_FILE="${STYLE_ALLOWLIST_FILE:-}"
STYLE_SKIP_TYPE_PATH_REGEX="${STYLE_SKIP_TYPE_PATH_REGEX:-(^|/)(lib|main|mod|macros)\\.rs$}"
STYLE_SKIP_SOURCE_TEST_PAIR_PATH_REGEX="${STYLE_SKIP_SOURCE_TEST_PAIR_PATH_REGEX:-(^|/)(lib|main|mod|macros)\\.rs$}"
STYLE_TEST_SUPPORT_DIR_REGEX="${STYLE_TEST_SUPPORT_DIR_REGEX:-(^|/)(support|common|fixtures|coverage_support)(/|$)}"

FAILURES=0

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
# shellcheck disable=SC1091 # Resolved from this script's own directory at runtime.
source "$script_dir/style/common.sh"
# shellcheck disable=SC1091 # Resolved from this script's own directory at runtime.
source "$script_dir/style/rules/tests.sh"
# shellcheck disable=SC1091 # Resolved from this script's own directory at runtime.
source "$script_dir/style/rules/types.sh"
# shellcheck disable=SC1091 # Resolved from this script's own directory at runtime.
source "$script_dir/style/rules/aggregation_imports.sh"
# shellcheck disable=SC1091 # Resolved from this script's own directory at runtime.
source "$script_dir/style/rules/rust_style.sh"

# Purpose: Print CLI usage, environment toggles, and allow-comment conventions.
print_usage() {
    echo "Usage: ./style-check.sh <cargo-workspace-root>"
    echo ""
    echo "Options:"
    echo "  --help     Show this help information"
    echo ""
    echo "Environment:"
    echo "  STYLE_SOURCE_DIR=${STYLE_SOURCE_DIR}"
    echo "  STYLE_TEST_DIR=${STYLE_TEST_DIR}"
    echo "  STYLE_ENFORCE_INLINE_TESTS=${STYLE_ENFORCE_INLINE_TESTS}"
    echo "  STYLE_ENFORCE_TEST_FILE_NAMES=${STYLE_ENFORCE_TEST_FILE_NAMES}"
    echo "  STYLE_ENFORCE_TEST_REDIRECTS=${STYLE_ENFORCE_TEST_REDIRECTS}"
    echo "  STYLE_ENFORCE_PUBLIC_TYPE_FILES=${STYLE_ENFORCE_PUBLIC_TYPE_FILES}"
    echo "  STYLE_ENFORCE_EXPLICIT_IMPORTS=${STYLE_ENFORCE_EXPLICIT_IMPORTS}"
    echo "  STYLE_ENFORCE_AGGREGATION_FILES=${STYLE_ENFORCE_AGGREGATION_FILES}"
    echo "  STYLE_TYPE_VISIBILITY=${STYLE_TYPE_VISIBILITY}      # public or all"
    echo "  STYLE_INCLUDE_TYPE_ALIASES=${STYLE_INCLUDE_TYPE_ALIASES}"
    echo "  STYLE_EXTRA_EXCLUDE_REGEX=${STYLE_EXTRA_EXCLUDE_REGEX}"
    echo "  STYLE_ALLOWLIST_FILE=${STYLE_ALLOWLIST_FILE:-<project root>/.qubit-style-allowlist}"
    echo "  STYLE_SKIP_TYPE_PATH_REGEX=${STYLE_SKIP_TYPE_PATH_REGEX}"
    echo "  STYLE_SKIP_SOURCE_TEST_PAIR_PATH_REGEX=${STYLE_SKIP_SOURCE_TEST_PAIR_PATH_REGEX}"
    echo "  STYLE_TEST_SUPPORT_DIR_REGEX=${STYLE_TEST_SUPPORT_DIR_REGEX}"
    echo "  RUST_STYLE_ANALYZE_SCRIPT=<project root>/.infra/bin/style-analyze.sh"
    echo "  RUST_STYLE_ANALYZER=rs-infra-style    # executable fallback without a project launcher"
    echo ""
    echo "File-level allow comments:"
    echo "  // qubit-style: allow all"
    echo "  // qubit-style: allow inline-tests"
    echo "  // qubit-style: allow test-file-name"
    echo "  // qubit-style: allow public-type-layout"
    echo "  // qubit-style: allow multiple-public-types"
    echo "  // qubit-style: allow type-file-name"
    echo "  // qubit-style: allow explicit-imports"
    echo ""
    echo "The multiple-public-types allow comment also requires a project-level"
    echo "allowlist entry in STYLE_ALLOWLIST_FILE using this format:"
    echo "  multiple-public-types | src/example.rs | Reason for keeping types together"
    echo ""
}

# Purpose: Invoke one mechanical rule under its canonical style-rule ID.
run_rule() {
    # shellcheck disable=SC2034 # Read by report_error in sourced common.sh.
    STYLE_ACTIVE_RULE="$1"
    shift
    "$@"
}

# Purpose: Run the installed Analyzer's copyright check and preserve the TSV contract.
check_copyright_headers() {
    local standard_directory="$1"
    local launcher="${RUST_STYLE_ANALYZE_SCRIPT:-$PROJECT_ROOT/.infra/bin/style-analyze.sh}"
    local requested="${RUST_STYLE_ANALYZER-rs-infra-style}"
    local description
    local analyzer
    local diagnostics
    local findings
    local finding
    local status=0
    local -a args=(--project "$PROJECT_ROOT" --format json)

    if [ -x "$launcher" ]; then
        if ! description=$("$launcher" --describe-analyzer) \
            || ! analyzer=$(jq -er '.executable | select(type == "string" and startswith("/"))' <<< "$description") \
            || [ ! -x "$analyzer" ]; then
            printf 'error: cannot resolve the installed Analyzer through %s\n' "$launcher" >&2
            return 2
        fi
    elif [ -e "$launcher" ] || [ -L "$launcher" ] || [ -n "${RUST_STYLE_ANALYZE_SCRIPT+x}" ]; then
        printf 'error: Analyzer launcher is unavailable: %s\n' "$launcher" >&2
        return 2
    elif ! analyzer=$(type -P -- "$requested"); then
        if [ -n "${RUST_STYLE_ANALYZER+x}" ] && [ -f "$requested" ] && [ -x "$requested" ]; then
            analyzer="$PROJECT_ROOT/$requested"
        else
            printf 'error: Analyzer executable is unavailable: %s; run update-infra.sh or set RUST_STYLE_ANALYZER\n' "$requested" >&2
            return 2
        fi
    fi

    if [ -n "$STYLE_SOURCE_DIR_EXPLICIT" ] || [ -n "$STYLE_TEST_DIR_EXPLICIT" ]; then
        args+=(--source-dir "$STYLE_SOURCE_DIR" --test-dir "$STYLE_TEST_DIR")
    fi
    diagnostics=$("$analyzer" "${args[@]}" copyright --check-headers --standards "$standard_directory") || status=$?
    if [ "$status" -gt 1 ]; then
        printf 'error: copyright header check could not complete (exit %s)\n' "$status" >&2
        return 2
    fi

    if ! findings=$(jq -sre --argjson status "$status" '
        select(length == 1) | .[0] | select(type == "array")
        | select((length > 0) == ($status == 1))
        | select(all(.[]; .code == "DOC-001" and (.path | type == "string")
                      and (.line | type == "number") and (.message | type == "string")))
        | map([.code, "FAIL", .path, .line, .message] | @tsv) | join("\n")
    ' <<< "$diagnostics"); then
        printf 'error: invalid copyright header diagnostics from %s\n' "$analyzer" >&2
        return 2
    fi
    if [ -n "$findings" ]; then
        while IFS= read -r finding; do
            printf '%s\n' "$finding"
            FAILURES=$((FAILURES + 1))
        done <<< "$findings"
    fi
}

# Purpose: Emit the complete Rust file inventory once for one Cargo package.
emit_package_inventory() {
    local package_root="$1"
    local source_root="$package_root/src"
    local test_root="$package_root/tests"
    local internal_test_root="$source_root/tests"
    local root
    local file

    for root in "$source_root" "$test_root" "$package_root/benches" "$package_root/fuzz" "$package_root/examples"; do
        [ -d "$root" ] || continue
        while IFS= read -r file; do
            case "$file" in
                "$internal_test_root"/*) report_file_role "internal-test" "$file" ;;
                "$source_root"/*) report_file_role "production" "$file" ;;
                "$test_root"/*) report_file_role "external-test" "$file" ;;
                "$package_root/benches"/*) report_file_role "benchmark" "$file" ;;
                "$package_root/fuzz"/*) report_file_role "fuzz" "$file" ;;
                "$package_root/examples"/*) report_file_role "example" "$file" ;;
            esac
        done < <(list_rs_files "$root")
    done
}

# Purpose: Check whether a crate root test-gates its src/tests module tree.
has_cfg_test_module_declaration() {
    local source_root="$1"
    local crate_root

    for crate_root in "$source_root/lib.rs" "$source_root/main.rs"; do
        [ -f "$crate_root" ] || continue
        awk '
            /^[[:space:]]*#\[[[:space:]]*cfg[[:space:]]*\([[:space:]]*test[[:space:]]*\)[[:space:]]*\][[:space:]]*$/ {
                pending_cfg_test = 1
                next
            }
            pending_cfg_test \
                && /^[[:space:]]*mod[[:space:]]+tests[[:space:]]*;[[:space:]]*$/ {
                found = 1
                next
            }
            pending_cfg_test \
                && (/^[[:space:]]*$/ || /^[[:space:]]*\/\// || /^[[:space:]]*#\[/) {
                next
            }
            { pending_cfg_test = 0 }
            END {
                exit found ? 0 : 1
            }
        ' "$crate_root" && return 0
    done
    return 1
}

# Purpose: Run all configured rules for one Cargo package or explicit directory set.
run_style_checks() {
    local source_root="$1"
    local test_root="$2"
    local internal_test_root="$3"
    local original_extra_exclude_regex="$STYLE_EXTRA_EXCLUDE_REGEX"
    local internal_test_rel
    local internal_test_regex

    internal_test_rel="${internal_test_root#"$PROJECT_ROOT"/}"
    if [ -d "$internal_test_root" ]; then
        if has_cfg_test_module_declaration "$source_root"; then
            internal_test_regex="^${internal_test_rel}(/|$)"
            if [ -n "$STYLE_EXTRA_EXCLUDE_REGEX" ]; then
                STYLE_EXTRA_EXCLUDE_REGEX="(${STYLE_EXTRA_EXCLUDE_REGEX})|(${internal_test_regex})"
            else
                STYLE_EXTRA_EXCLUDE_REGEX="$internal_test_regex"
            fi
        else
            report_error "$internal_test_rel" "0" \
                "src/tests must be connected from the crate root with #[cfg(test)] mod tests;"
        fi
    fi

    # Production-only rules must not classify src/tests as production source.
    run_rule TEST-001 check_inline_tests "$source_root"
    run_rule ORG-001 check_public_type_files "$source_root"
    if [ "$STYLE_ENFORCE_AGGREGATION_FILES" = "1" ]; then
        run_rule ORG-003 check_aggregation_files_in_root "$source_root"
    fi
    if [ "$STYLE_ENFORCE_EXPLICIT_IMPORTS" = "1" ]; then
        run_rule IMPORT-001 check_explicit_imports_in_root "$source_root"
        run_rule IMPORT-001 check_rust_style_in_root "$source_root"
    fi

    STYLE_EXTRA_EXCLUDE_REGEX="$original_extra_exclude_regex"

    # External and crate-internal test trees share test-code conventions.
    run_rule TEST-003 check_test_file_names "$test_root" 1
    run_rule TEST-002 check_test_discovery "$test_root"
    run_rule TEST-003 check_test_file_names "$internal_test_root"
    run_rule TEST-004 check_test_redirects "$test_root"
    run_rule TEST-004 check_test_redirects "$internal_test_root"
    if [ "$STYLE_ENFORCE_AGGREGATION_FILES" = "1" ]; then
        run_rule ORG-003 check_aggregation_files_in_root "$test_root"
        run_rule ORG-003 check_aggregation_files_in_root "$internal_test_root"
    fi
    if [ "$STYLE_ENFORCE_EXPLICIT_IMPORTS" = "1" ]; then
        run_rule IMPORT-001 check_explicit_imports_in_root "$test_root"
        run_rule IMPORT-001 check_explicit_imports_in_root "$internal_test_root"
        run_rule IMPORT-001 check_rust_style_in_root "$test_root"
        run_rule IMPORT-001 check_rust_style_in_root "$internal_test_root"
    fi
}

# Purpose: Run style rules for Cargo workspace default members.
run_workspace_style_checks() {
    local metadata
    local package_rows
    local package_name
    local manifest_path
    local package_root
    local source_root
    local test_root
    local internal_test_root

    require_command cargo
    metadata=$(cargo metadata --no-deps --format-version 1)
    package_rows=$(jq -r '
        . as $metadata
        | .workspace_default_members[] as $member_id
        | .packages[]
        | select(.id == $member_id)
        | [.name, .manifest_path]
        | @tsv
    ' <<< "$metadata")
    if [ -z "$package_rows" ]; then
        echo "error: Cargo metadata did not report any workspace default members" >&2
        exit 1
    fi

    while IFS=$'\t' read -r package_name manifest_path; do
        package_root=$(dirname "$manifest_path")
        source_root="$package_root/src"
        test_root="$package_root/tests"
        internal_test_root="$package_root/src/tests"
        STYLE_SOURCE_DIR="${source_root#"$PROJECT_ROOT"/}"
        STYLE_TEST_DIR="${test_root#"$PROJECT_ROOT"/}"
        printf 'PACKAGE\tINFO\t%s\t0\tChecking Cargo package\n' "$package_name"
        emit_package_inventory "$package_root"
        run_style_checks "$source_root" "$test_root" "$internal_test_root"
    done <<< "$package_rows"
}

# Purpose: Parse arguments, initialize context, and run all configured style rules.
main() {
    local project_root_arg="${1:-}"
    local source_root
    local test_root
    local internal_test_root

    case "$project_root_arg" in
        --help | -h )
            print_usage
            exit 0
            ;;
        "" )
            echo "error: cargo workspace root is required" >&2
            print_usage >&2
            exit 1
            ;;
    esac

    require_command python3
    local standard_directory
    standard_directory=$(python3 "$script_dir/rust_style_standard.py")
    printf 'STANDARD\tINFO\t%s\t0\tGitHub main Rust standard snapshot\n' "$standard_directory"

    require_command awk
    require_command basename
    require_command dirname
    require_command find
    require_command grep
    require_command jq
    require_command sed
    require_command tr
    require_command wc

    PROJECT_ROOT="$project_root_arg"
    # Resolve symlinks so paths from cargo metadata and find share one root.
    PROJECT_ROOT=$(cd "$PROJECT_ROOT" && pwd -P)
    if [ -z "$STYLE_ALLOWLIST_FILE" ]; then
        STYLE_ALLOWLIST_FILE="$PROJECT_ROOT/.qubit-style-allowlist"
    fi
    cd "$PROJECT_ROOT"

    if [ ! -f "$PROJECT_ROOT/Cargo.toml" ]; then
        echo "error: '$PROJECT_ROOT' does not contain Cargo.toml" >&2
        exit 1
    fi
    printf 'WORKSPACE\tINFO\t%s\t0\tRust style check started\n' "$PROJECT_ROOT"
    check_copyright_headers "$standard_directory"

    if [ -n "$STYLE_SOURCE_DIR_EXPLICIT" ] || [ -n "$STYLE_TEST_DIR_EXPLICIT" ]; then
        source_root="$PROJECT_ROOT/$STYLE_SOURCE_DIR"
        test_root="$PROJECT_ROOT/$STYLE_TEST_DIR"
        internal_test_root="$source_root/tests"
        emit_package_inventory "$PROJECT_ROOT"
        run_style_checks "$source_root" "$test_root" "$internal_test_root"
    else
        run_workspace_style_checks
    fi

    if [ "$FAILURES" -gt 0 ]; then
        printf 'SUMMARY\tFAIL\t.\t0\tRust style checks found %s issue(s)\n' "$FAILURES"
        exit 1
    fi

    printf 'SUMMARY\tPASS\t.\t0\tRust style checks passed\n'
}

main "$@"
