def row($name; $record; $log):
  "| \($name) | \($record.status) | \($record.elapsed_seconds // "-") | \($log) |";

"Suite result: **\(.status)**",
"",
"Source manifest: `\(.source_manifest_sha256 // "not recorded")`  ",
"Executable: `\(.binary_sha256 // "not recorded")`",
"",
"| Phase | Result | Seconds | Evidence file |",
"| --- | --- | ---: | --- |",
(.phases[] | row(.name; .; "`\(.log)`")),
(if .verification then row("verify"; .verification; "-") else empty end)
