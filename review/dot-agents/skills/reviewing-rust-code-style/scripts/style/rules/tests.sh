#!/bin/bash
################################################################################
#
#    Copyright (c) 2026.
#    Haixing Hu, Qubit Co. Ltd.
#
#    All rights reserved.
#
################################################################################

# Purpose: Scan one Rust file for test attributes that must stay out of src/.
scan_test_attributes() {
    local file="$1"

    awk '
        /^[[:space:]]*#\[[[:space:]]*cfg[[:space:]]*\([[:space:]]*test[[:space:]]*\)[[:space:]]*\]/ {
            print FNR ":#[cfg(test)]"
        }
        /^[[:space:]]*#\[[[:space:]]*test([[:space:]]*\([^]]*\))?[[:space:]]*\]/ {
            print FNR ":#[test]"
        }
        /^[[:space:]]*#\[[[:space:]]*([[:alnum:]_]+::)+test([[:space:]]*\([^]]*\))?[[:space:]]*\]/ {
            print FNR ":#[...::test]"
        }
    ' "$file"
}

# Purpose: Enforce that source files do not contain inline test attributes.
check_inline_tests() {
    local source_root="$1"
    local file
    local rel_path
    local hit
    local line
    local attr

    [ "$STYLE_ENFORCE_INLINE_TESTS" = "1" ] || return 0
    if [ ! -d "$source_root" ]; then
        echo "warning: source directory '$source_root' does not exist; skipping inline test checks"
        return 0
    fi

    while IFS= read -r file; do
        rel_path="${file#"$PROJECT_ROOT"/}"
        is_extra_excluded "$rel_path" && continue
        has_style_allow "$file" "inline-tests" && continue

        while IFS= read -r hit; do
            [ -n "$hit" ] || continue
            line="${hit%%:*}"
            attr="${hit#*:}"
            report_error "$rel_path" "$line" \
                "test code must live under '$STYLE_TEST_DIR/'; found $attr in source"
        done < <(scan_test_attributes "$file")
    done < <(list_rs_files "$source_root")
}

# Purpose: Enforce naming conventions for files under the tests directory.
check_test_file_names() {
    local test_root="$1"
    local allow_cargo_main="${2:-0}"
    local file
    local rel_path
    local base_name
    local nested_path

    [ "$STYLE_ENFORCE_TEST_FILE_NAMES" = "1" ] || return 0
    [ -d "$test_root" ] || return 0

    while IFS= read -r file; do
        rel_path="${file#"$PROJECT_ROOT"/}"
        is_extra_excluded "$rel_path" && continue
        [[ "$rel_path" =~ $STYLE_TEST_SUPPORT_DIR_REGEX ]] && continue
        has_style_allow "$file" "test-file-name" && continue

        base_name=$(basename "$file")
        nested_path="${file#"$test_root"/}"
        case "$base_name" in
            mod.rs | *_tests.rs)
                ;;
            main.rs)
                if [ "$allow_cargo_main" = "1" ] \
                    && [[ "$nested_path" == */main.rs && "${nested_path%/*}" != */* ]]; then
                    continue
                fi
                report_error "$rel_path" "0" \
                    "only a direct Cargo test target may use 'main.rs'"
                ;;
            *)
                report_error "$rel_path" "0" \
                    "test files should be named '*_tests.rs' or 'mod.rs'"
                ;;
        esac
    done < <(list_rs_files "$test_root")
}

# Purpose: Require nested test modules to be reachable from a Cargo test target.
has_test_module_declaration() {
    local source="$1"
    local module="$2"
    [ -f "$source" ] && grep -Eq "^[[:space:]]*(pub(\\([^)]*\\))?[[:space:]]+)?mod[[:space:]]+$module[[:space:]]*;" "$source"
}

check_test_discovery() {
    local test_root="$1"
    local file
    local rel_path
    local nested_path
    local stem
    local parent
    local index
    local part
    local source
    local entry
    local found
    local -a modules

    [ -d "$test_root" ] || return 0
    while IFS= read -r file; do
        rel_path="${file#"$PROJECT_ROOT"/}"
        is_extra_excluded "$rel_path" && continue
        [[ "$rel_path" =~ $STYLE_TEST_SUPPORT_DIR_REGEX ]] && continue
        nested_path="${file#"$test_root"/}"
        [[ "$nested_path" == */* ]] || continue
        if [[ "$nested_path" == */main.rs && "${nested_path%/*}" != */* ]]; then
            continue
        fi
        stem="${nested_path%.rs}"
        IFS='/' read -r -a modules <<< "$stem"
        case "${modules[${#modules[@]} - 1]}" in
            mod | main) unset 'modules[${#modules[@]} - 1]' ;;
        esac
        [ "${#modules[@]}" -gt 0 ] || continue
        found=1
        for ((index=${#modules[@]} - 1; index >= 1; index--)); do
            parent="$test_root"
            for ((part=0; part<index; part++)); do
                parent="$parent/${modules[part]}"
            done
            source="$parent/mod.rs"
            if [ "$index" -eq 1 ] && [ -f "$parent/main.rs" ]; then
                source="$parent/main.rs"
            elif [ ! -f "$source" ] && [ -f "$parent.rs" ]; then
                source="$parent.rs"
            fi
            if ! has_test_module_declaration "$source" "${modules[index]}"; then
                found=0
                break
            fi
        done
        if [ "$found" -eq 1 ] && [ ! -f "$test_root/${modules[0]}/main.rs" ]; then
            found=0
            for entry in "$test_root"/*_tests.rs; do
                if has_test_module_declaration "$entry" "${modules[0]}"; then
                    found=1
                    break
                fi
            done
        fi
        if [ "$found" -eq 0 ]; then
            report_error "$rel_path" "0" \
                "nested test module is not reachable from a Cargo test target through mod declarations"
        fi
    done < <(list_rs_files "$test_root")
}

# Purpose: Scan one Rust test file for source redirections that hide real tests.
scan_test_redirects() {
    local file="$1"

    awk '
        /^[[:space:]]*include![[:space:]]*\(/ {
            line = $0
            sub(/^[[:space:]]*/, "", line)
            print FNR ":include! macro:" line
        }
        /^[[:space:]]*#\[[[:space:]]*path[[:space:]]*=/ {
            line = $0
            sub(/^[[:space:]]*/, "", line)
            print FNR ":#[path] attribute:" line
        }
    ' "$file"
}

# Purpose: Enforce that test-pair files contain their concrete test code.
check_test_redirects() {
    local test_root="$1"
    local file
    local rel_path
    local hit
    local line
    local redirect_kind
    local redirect_text

    [ "$STYLE_ENFORCE_TEST_REDIRECTS" = "1" ] || return 0
    [ -d "$test_root" ] || return 0

    while IFS= read -r file; do
        rel_path="${file#"$PROJECT_ROOT"/}"
        is_extra_excluded "$rel_path" && continue
        [[ "$rel_path" =~ $STYLE_TEST_SUPPORT_DIR_REGEX ]] && continue
        if [ -n "$(scan_test_attributes "$file")" ]; then
            continue
        fi

        while IFS= read -r hit; do
            [ -n "$hit" ] || continue
            line="${hit%%:*}"
            redirect_kind="${hit#*:}"
            redirect_kind="${redirect_kind%%:*}"
            redirect_text="${hit#*:*:}"
            report_error "$rel_path" "$line" \
                "test files must contain concrete tests directly; remove $redirect_kind '$redirect_text'"
        done < <(scan_test_redirects "$file")
    done < <(list_rs_files "$test_root")
}
