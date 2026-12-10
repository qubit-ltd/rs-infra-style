#!/bin/bash
################################################################################
#
#    Copyright (c) 2026.
#    Haixing Hu, Qubit Co. Ltd.
#
#    All rights reserved.
#
################################################################################

# Purpose: Ensure a required external command exists in PATH.
require_command() {
    if ! command -v "$1" > /dev/null 2>&1; then
        echo "error: required command '$1' was not found" >&2
        exit 1
    fi
}

# Purpose: Emit one stable machine-readable style violation and count it.
report_error() {
    local file="$1"
    local line="$2"
    local message="$3"
    local rule_id="${STYLE_ACTIVE_RULE:-SCRIPT-001}"

    case "$message" in
        *"Rustdoc comments must precede attributes"*) rule_id="DOC-003" ;;
        *"unused_imports"*) rule_id="IMPORT-001" ;;
    esac
    printf '%s\tFAIL\t%s\t%s\t%s\n' "$rule_id" "$file" "$line" "$message"
    FAILURES=$((FAILURES + 1))
}

# Purpose: Emit one stable machine-readable inventory record.
report_file_role() {
    local role="$1"
    local file="$2"
    local rel_path="${file#"$PROJECT_ROOT"/}"

    printf 'FILE\t%s\t%s\t0\t\n' "$role" "$rel_path"
}

# Purpose: Check whether a file has an inline allow comment for a rule.
has_style_allow() {
    local file="$1"
    local rule="$2"

    grep -Fq "qubit-style: allow all" "$file" \
        || grep -Fq "qubit-style: allow $rule" "$file"
}

# Purpose: Require both inline allow and allowlist entry for restricted exceptions.
has_approved_style_allow() {
    local file="$1"
    local rel_path="$2"
    local rule="$3"

    grep -Fq "qubit-style: allow $rule" "$file" || return 1
    [ -f "$STYLE_ALLOWLIST_FILE" ] || return 1

    awk -v expected_rule="$rule" -v expected_path="$rel_path" '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            return value
        }

        /^[[:space:]]*(#|$)/ {
            next
        }

        {
            field_count = split($0, fields, /\|/)
            if (field_count < 3) {
                next
            }

            rule = trim(fields[1])
            path = trim(fields[2])
            reason = trim(fields[3])
            if (rule == expected_rule && path == expected_path && reason != "") {
                found = 1
            }
        }

        END {
            exit found ? 0 : 1
        }
    ' "$STYLE_ALLOWLIST_FILE"
}

# Purpose: Apply repository-wide extra exclusion regex to a relative path.
is_extra_excluded() {
    local rel_path="$1"

    [ -n "$STYLE_EXTRA_EXCLUDE_REGEX" ] && [[ "$rel_path" =~ $STYLE_EXTRA_EXCLUDE_REGEX ]]
}

# Purpose: Convert a Rust type name from PascalCase to snake_case.
snake_case_type_name() {
    local type_name="$1"

    printf '%s' "$type_name" \
        | sed -E 's/([A-Z]+)([A-Z][a-z])/\1_\2/g; s/([a-z0-9])([A-Z])/\1_\2/g' \
        | tr '[:upper:]' '[:lower:]'
}

# Purpose: List Rust source files under a directory in stable sorted order.
list_rs_files() {
    local dir="$1"

    [ -d "$dir" ] || return 0
    find "$dir" -type d \( -name target -o -name generated -o -name vendor \) -prune -o -type f -name '*.rs' -print | LC_ALL=C sort
}
