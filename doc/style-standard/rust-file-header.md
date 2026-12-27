# Rust File Headers and Project Licenses

## Project copyright policy

Declare the copyright policy in `.infra/style/copyright.toml` at the project root.

```toml
format = 1
owner = "Example Team"
minimum_year = 2020
license = "MIT"
reason = "This project uses its team's established copyright notice."

[header]
template = "spdx"
```

Set `format` to `1`. Supply a nonempty single-line copyright holder without
placeholders in `owner` and a four-digit starting year in `minimum_year`.
`license` takes a single SPDX license identifier or the reserved value
`private`. `reason` and `[header].template` are optional.

The tool selects a default template from `license`. To select a template
explicitly, set `[header].template` to its name. A fixed SPDX identifier in a
template must match the project license. Private project headers omit the SPDX
identifier.

| Project license | Default template | Template file |
| --- | --- | --- |
| `Apache-2.0` | `apache-2.0` | `templates/copyright-headers/apache-2.0.txt` |
| Other SPDX identifier | `spdx` | `templates/copyright-headers/spdx.txt` |
| `private` | `private` | `templates/copyright-headers/private.txt` |

| Optional template | Usage |
| --- | --- |
| `private-banner` | Seven-line header with an “All rights reserved.” notice. Set `license = "private"`. |
| `spdx-banner` | Seven-line header with an SPDX identifier from the project’s `license` setting. |
| `spdx-file-year` | Compact SPDX header that uses a single year. |

The banner templates print `owner` as supplied, including any punctuation
in a name such as `Bitomic Inc.`.

Projects using the legacy `[header]` table in `.infra/style/analysis.toml`
keep the Apache-2.0 template and its `owner` and `minimum_year` overrides,
with a required `reason`. Declaring both policies produces a configuration
error. To migrate, write the owner, starting year, and license in
`copyright.toml` and remove the legacy `[header]` table. Without a project
policy, the tool uses the seven-line Apache-2.0 header for Haixing Hu with a
starting year of 2025.

## Template placeholders

Add a UTF-8 `<name>.txt` file to `templates/copyright-headers/` to publish a named
header. Its contents are the complete header, including the Rust `//`
prefixes and any banner lines. Projects select its file stem in
`[header].template`. Match the fixed text exactly and resolve placeholders
when writing a header, using the UTC calendar year.

| Placeholder | Rendering and validation |
| --- | --- |
| `{{today.year}}` | Render the current four-digit calendar year. Validation accepts historical years that meet the policy. |
| `{{header.owner}}` | Project copyright holder. |
| `{{header.minimum_year}}` | Project starting year. |
| `{{header.years}}` | Render the range from the starting year to the current year, for example `2020 - 2026`. Render a single year when both years are equal. Validation accepts a single four-digit year at or after the starting year or a valid range beginning at the starting year. |
| `{{header.spdx}}` | Configured SPDX identifier, for projects that declare a public license. |

## Checking and repairing Rust file headers

- Preserve a complete conforming header exactly, including its existing year or range.
- When the header is missing, insert the complete rendered template at the top of the file.
- Repair a recognizable nonconforming block in place. Preserve its accepted
  year or range. Review ambiguous blocks before changing them.
- Correct generated headers in their generator or template where possible.
  Retain the upstream license in vendored third-party source and document the exception.

`check`, `analyze`, and `copyright --check-headers` report missing or
nonconforming headers and suggest repairs. These commands are read-only.
Run `fix --headers` to opt into repairs as part of formatting.

## Migrating repository headers

Use `migrate-copyright --template <name> --dry-run` to see the planned file
changes. The command uses the current directory by default. Pass `--project`
to select a directory within a Git worktree. Supply `--owner`, `--minimum-year`, or
`--license` to override the current policy. Supply `--year` for reproducible
rendering across calendar years. Without it, newly replaced headers use the
current UTC year and already conforming headers keep their dates.

Apply the migration by omitting `--dry-run`. The command discovers tracked and
unignored Rust files under the selected directory, validates the entire batch,
and rewrites the headers and the directory's `.infra/style/copyright.toml`.
Selecting the Git repository root migrates the whole worktree. The command moves
an active legacy copyright override out of `analysis.toml` during the same operation.
Ambiguous old headers and unsafe paths stop the migration before it writes
files. Use the separate license command to write the root `LICENSE`.

## Writing the root LICENSE

`copyright --write-license` writes the root `LICENSE` using the full template
at `templates/licenses/Apache-2.0.txt` or `templates/licenses/MIT.txt`.
To publish a license template, add a UTF-8 file named `<license>.txt` to
`templates/licenses/`. Its contents are the complete license text, and its
file stem must match the configured `license` exactly.
An identical `LICENSE` already satisfies the command. Replacing different
contents requires `--replace`. For any configured value without a bundled
`LICENSE` template, including `private`, the write command reports the missing
template. Header checking also supports projects whose license has no bundled
`LICENSE` template. The regular `check` and `fix` commands only handle project
style and Rust source files.

The build embeds the documents from `doc/style-standard/` and the templates
from the repository’s top-level `templates/` directory. A review snapshot keeps
the documents at its root and both template sets under `templates/`. Its digest
covers both.
