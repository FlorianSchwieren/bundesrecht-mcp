# Source: gesetze-im-internet.de

## Contents

The consolidated current text of German federal laws and regulations, published by the Federal Ministry of Justice together with juris. The table of contents `https://www.gesetze-im-internet.de/gii-toc.xml` lists one XML archive per law.

## What it is good for

- Reading the current wording of a federal norm and its place in the law.
- Finding which federal norms mention a term.

## What it is not good for

- Legally binding text: only the Bundesgesetzblatt is binding.
- Earlier versions: the source serves only the current text. This server keeps its own dated snapshots, so `as_of` can only return versions it downloaded itself.
- State law, EU law, court decisions and draft bills: not part of this source.

## Identifiers

- `law_id` is the folder name the source uses, for example `bgb`, `stgb` or `milog`.
- A norm `key` is a slug of its label: `§ 823` becomes `p823`, `Art 1` becomes `art1`, `Anlage 2` becomes `anlage2`. A label that occurs twice in one law gets `-2`, `-3` and so on.
- `section` is the path of parts, chapters and sections that contain the norm.

## Known problems

- Tables are flattened to lines with ` | ` between cells, and images appear as `[Bild: file]` without the image.
- Footnotes are appended to the norm text as `Fußnote:`.
- A norm that was repealed usually keeps its label with the title `(weggefallen)` and no text.
- The `Stand` line comes from the source and says which amendment the text includes; it is not checked here.

## Citation

Every tool result carries `citation.id`, such as `bundesrecht:bgb/p823@2026-12-03`: server, law, norm and the snapshot date of the text.

## Licence

Laws and regulations are official works that § 5 UrhG excludes from copyright protection. The source's own terms for its presentation and download service have not been reviewed by this project.
