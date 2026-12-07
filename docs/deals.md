# Sponsor deals

The optional local pipeline records sponsor leads and tracks their stages: new,
drafted, sent, replied, quoted, negotiating, accepted, declined, lost and
expired. Enable `deals` in the instance config and place its store in a private
directory at an absolute path outside every repository and the config directory. This deliberately deviates from the
specification’s “under the instance directory” wording: instance directories are
git work trees that may be committed or published. The directory is created
owner-only when needed and must meet the ownership checks. The store-opening check cannot know build destinations: they are command
arguments, not config fields. Site and kit builds refuse destinations equal to,
inside, or containing the store directory. The assets root is also supplied as
a build argument; choose it separately from the store.

`reach-around deals --help` lists the local commands. Add a lead, move its stage,
and record a sent quote. `due` refreshes and lists the contact-free summary
without sending. Follow-ups become due three and ten days after a quote is sent;
completed follow-ups and quote expiry can trigger automatic stage changes. Deal
records can also generate deliverable and flight reminders. Owner moves are
ordered against automatic transitions.

`notify --dry-run` prints the summary without sending. `notify` sends a daily
contact-free summary via Pushover. An ambiguous delivery retains its claim to
avoid sending twice; review it before using `release --date YYYY-MM-DD --force`.
This owner-side notifier is local and separate from the Worker alert system.

The hand-off `export` supports CSV and JSON and carries an allowlist of pipeline
fields, excluding contacts and notes. `backup` is a full owner-only CSV or JSON
backup containing private records and delivery state. Both refuse overwrites
unless `--overwrite` is given. Restore requires an empty store. Protect backups
as private information. `reach-around deals backup` writes an owner-only file
to a directory the owner names, outside every repository. The owner is responsible
for backing up the store itself using their own tooling.

The config contains environment variable names only, never credentials. Supply
Pushover credentials through Doppler or the owner's own environment, never in the
config file.

Config validation rejects relative store paths and parent references with a field-level error.

The following fixed labels are the target refusal vocabulary. Some are not yet
emitted by the CLI; label coverage is incomplete:

| Label | Meaning |
| --- | --- |
| `path crosses a symlink` | A path component is a symbolic link. |
| `directory is inside a git work tree` | The directory is in a repository. |
| `directory is inside the config directory` | The directory overlaps the config directory. |
| `directory overlaps a protected output directory` | The directory overlaps a protected output. |
| `directory is group or world writable` | The directory permissions are too broad. |
| `directory is not owned by the current user` | The directory has another owner. |
| `store schema is newer than this version` | The store requires a newer version. |
| `store schema version is not supported` | No migration supports this schema version. |
| `store is locked` | Another operation holds the store lock. |

Store checks run when the store opens; builds check their destination against the
store directory.

Deal notification settings contain names only; the validator cannot prove a name is not a secret, so keep secrets out of config and use a secret scanner.

Restore refuses invalid ordering values with `backup has an invalid sequence` and
duplicate nonzero ordering values with `backup has colliding sequences`.

## Force-releasing a claim

Force release is an owner act that clears a claim after an ambiguous outcome. Do not
force-release while a notify run may still be in flight. A release between the last
check and the HTTP request can result in a duplicate notification. The tool narrows
this window with a transactional check immediately before the request, but cannot
close it without holding a lock across network I/O.
