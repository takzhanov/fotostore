# Fotostore Roadmap

## Current State

Implemented and working:

- canonical ingest into `catalog.sqlite` + `store/`
- directory import
- zip import
- dedup by `sha256`
- sidecar JSON storage and basic extracted fields
- import audit
- preview cache for image media
- preview pre-generation
- simple browser UI
- background import from UI

Current UI pages:

- `Imports`
- `New Import`
- `All Files`
- `Timeline`
- `Problems`
- `Duplicates`
- file detail

## Canonical Data vs Derived Data

Canonical:

- `catalog.sqlite`
- `store/media/...`
- `store/sidecar/...`
- `store/other/...`

Derived / recomputable:

- preview cache
- timeline ordering
- problem lists
- future media/sidecar matching
- future derived date facts

## Known Limits

- no explicit match layer yet
- no canonical derived date table yet
- timeline currently uses sidecar-title-to-basename heuristic
- problem pages currently use heuristic matching
- no embedded EXIF/video metadata catalog yet
- no poster-frame previews for video yet
- no progress reporting for background imports beyond batch status

## Next Steps

### 1. Match Layer

Add a recomputable match model between media and sidecars:

- candidate matches
- current best match
- match method
- confidence / ambiguity markers

Target outcome:

- stop using ad-hoc `sidecar.title == media.basename` directly inside UI queries
- centralize pairing logic in one derived layer

### 2. Derived Media Facts

Add a recomputable derived facts layer per media item:

- effective timestamp
- timestamp source
- sidecar GPS presence
- later: embedded GPS/date presence
- conflict flags

Target outcome:

- timeline and problem views run on stable derived facts
- better auditability and easier future metadata embedding

### 3. Video Preview Support

Add preview support for video:

- on-demand poster frame generation
- pre-generation for poster frames
- use poster frames in timeline and file lists

Target outcome:

- mixed photo/video timeline becomes usable

### 4. Better Background Import UX

Improve browser-side operational UX:

- “import started” confirmation with batch link
- clearer running/completed status on imports page
- optional log snippet or last-updated timestamp

Target outcome:

- long imports become easier to monitor

### 5. Embedded Metadata Catalog

Index embedded file metadata in DB:

- image EXIF date
- image GPS
- video creation date
- later: camera metadata

Target outcome:

- distinguish “GPS exists only in sidecar” vs “GPS already in file”
- prepare for safe embed workflows

### 6. Metadata Embedding Tools

Once match + derived facts are stable:

- write missing date/GPS back into files (carefully, opt-in)
- start with copies / normalized outputs
- later consider in-place workflows with safety checks

Target outcome:

- reduce long-term dependence on sidecar JSON

## Practical Priority

Recommended order:

1. match layer
2. derived media facts
3. video previews
4. embedded metadata catalog
5. metadata embedding tools
