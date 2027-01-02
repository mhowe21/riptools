# riptools

Command-line tools for archiving disc rips (MakeMKV → Jellyfin):

| Command | What it does |
|---|---|
| `riptools identify` | Works out which TV episode each title on a disc is, shows the proposed names, and renames the files after you confirm. |
| `riptools fixsubs` | Fixes OCR mistakes in `.srt` subtitles made by Subtitle Edit. Also available as plain `fixsubs`. |

Both use **Claude through the [Claude Code](https://claude.com/claude-code) CLI**, so they run on your Claude subscription (any plan that includes Claude Code). No API key or other account is needed (an optional free TMDb key makes `identify` match Jellyfin's episode numbers). As a backup, both can use a **local model through [LM Studio](https://lmstudio.ai)** or any OpenAI-compatible server (`--local`; `identify` needs a vision model).

---

## Requirements

| What | Needed for |
|---|---|
| Python 3.9 or newer | everything (standard library only, nothing to `pip install`) |
| [Claude Code](https://claude.com/claude-code) (`claude`), installed and logged in | everything, unless you use `--local` |
| [ffmpeg](https://ffmpeg.org) (`ffmpeg` and `ffprobe`) | `identify` |
| LM Studio or another OpenAI-compatible server | only `--local` |

The tools find `claude`, `ffmpeg` and `ffprobe` on your `PATH`.

## Install

Clone the repo wherever you keep code, then put the two launchers in `bin/` on your `PATH`. Symlinks are easiest, because the launchers find the code next to them even through a link:

```bash
git clone https://github.com/<you>/riptools.git
cd riptools
ln -s "$PWD/bin/riptools" ~/.local/bin/riptools   # any folder on your PATH works
ln -s "$PWD/bin/fixsubs"  ~/.local/bin/fixsubs    # optional: the short fixsubs command
```

Updating is just `git pull`; the links keep pointing at the new code. Without links, run it from the repo folder with `python3 -m riptools <command> ...`.

### Match Jellyfin's episode numbers (optional, recommended)

`identify` gets episode names and numbers from TVMaze out of the box, with no account needed. Jellyfin uses **TMDb** instead, and the two sometimes number a show differently. Batman: The Animated Series is one example (production vs. broadcast order). To get the same numbers Jellyfin uses, give `identify` a free TMDb key:

1. Create a free account at [themoviedb.org](https://www.themoviedb.org), then go to **Settings → API** and request a key (choose "Developer", personal use).
2. Run `riptools identify --set-tmdb-key` and paste either the **API Key** or the **API Read Access Token**. It checks the key and saves it to `~/.config/riptools/config.json` (readable only by you).
   Or set it in your shell instead: `export TMDB_API_KEY=...` in `~/.zshrc`.

From then on `identify` uses TMDb automatically. `--source tvmaze` switches back for one run.

## Layout

| Path | What it is |
|---|---|
| `bin/riptools`, `bin/fixsubs` | launchers |
| `riptools/cli.py` | subcommand dispatch |
| `riptools/identify.py` | `riptools identify` |
| `riptools/fixsubs.py` | `riptools fixsubs` |
| `riptools/claude.py` | shared Claude Code / local-model calls (text and images) |

---

# riptools identify

TV discs rarely say which episode is which: MakeMKV gives you `..._t01.mkv`, `..._t02.mkv` and so on. `identify` looks at the opening minutes of each title (where most shows put the episode title card and credits), matches them against the show's episode list, and proposes names like:

```
Batman - The Animated Series (1992) - S01E02 - On Leather Wings.mkv
```

## Quick start

```bash
riptools identify "/path/to/rips/BATMAN™- The Complete Animated Series Disc 1"
```

1. It guesses the show from the folder name ("BATMAN™- The Complete Animated Series Disc 1" → "Batman The Animated Series"), searches TMDb (or TVMaze if no TMDb key is set), and asks you to pick from the top matches. Use `--show "Name"` if the folder name is unhelpful.
2. It finds duplicates and extras, then asks Claude about each remaining title (3 at a time). A 14-title disc takes about a minute.
3. It shows a table and waits:

```
 x t01  -> extras/  (same video as t02 (other audio: commentary/alt mix?))
   t02  Batman - The Animated Series (1992) - S01E02 - On Leather Wings.mkv
        [high] The title card reads 'On Leather Wings' ...
 ~ t05  ...                       '~' = medium confidence, '?' = low or a conflict
```

Then it asks:

```
Press Enter to rename as shown  ·  m = choose title by title  ·  q = quit
>
```

- **Just press Enter** to rename everything as shown. Most of the time this is all you need.
- **m** opens manual mode (below), where you can change any title.
- **q** quits without renaming anything. The answers stay cached, so the next run shows the table again straight away.

### Manual mode

A full-screen list with one row per title. Each row starts on what `identify` suggested:

```
 Batman - The Animated Series (1992)                     ↑↓ move · Enter next
 > [A] t02  Batman - The Animated Series (1992) - S01E02 - On Leather Wings.mkv   high
            The title card reads 'On Leather Wings'
   [A] t05  Batman - The Animated Series (1992) - S01E06 - ...mkv               medium
            same episode as t07
   [X] t01  -> extras/
            same video as t02 (other audio: commentary/alt mix?)
   [I] t09  leave as is (..._t09.mkv)
            not an episode?
   ──  Done: review and rename  ──
 A accept  I ignore (keep name)  X move to extras  R rename…  ·  q/Esc cancel
```

| Key | What it does |
|---|---|
| ↑ / ↓ | Move between titles |
| Enter | Go to the next title (leaves this one as it is). On **Done**, finish. |
| A | Accept the suggestion |
| I | Ignore: keep the file's current name |
| X | Move the file to `extras/` |
| R | Rename: type an episode (`S01E06` or `1x06`) or a whole file name, then Enter. Esc cancels. |
| q / Esc | Leave manual mode and throw away the changes made in it |

After **Done** you see the table again with your changes and the same prompt. Nothing is renamed until you press Enter there.

If you'd rather type, the prompt also takes `t05=S01E06`, `t05=x` (extras) and `t05=-` (leave as is), with several separated by commas.

## How it decides

- **Episode list:** from [TMDb](https://www.themoviedb.org) when a key is set (see *Match Jellyfin's episode numbers*), so the `SxxEyy` numbers match what Jellyfin expects. Without a key it uses [TVMaze](https://www.tvmaze.com) (free, no account), whose order sometimes differs from Jellyfin's. The first line of output says which one is in use. Switching source for a folder asks Claude again, because the old answers' numbers belong to the other list.
- **Frames:** ffmpeg takes one frame every 4 seconds from the first 4 minutes and tiles them into 2 contact sheets. Claude reads the title card if there is one; otherwise it goes by credits, characters and plot against the episode summaries. If a `.srt` with the same name sits next to the video, its first lines are sent too, which helps shows without title cards.
- **Confidence:** *high* = it read a title on screen, and that title was found in the episode list. The episode number then comes from that lookup, not from Claude, because Claude can read a title correctly and still pick the wrong number in a long list. *Medium* = credits or plot point to one episode; *low* = a guess. Two titles that claim the same episode are both marked low.
- **Duplicates:** titles with the same length and identical video frames (MakeMKV often rips an episode twice, the second time with commentary or another audio mix). The copy with more audio languages is kept as the episode; the other goes to `extras/`.
- **Extras:** titles shorter than 40% of the typical length go to `extras/`. Unusually long titles are marked as a possible "play all".
- **Wrong show:** if the frames don't match anything in the list, the title is left as is with a note such as `saw "On Leather Wings", which is not in this list (wrong show or --season?)`.

## What it writes

Next to the videos:

| File | What it is |
|---|---|
| `extras/` | Duplicates and extras, with their original names |
| `riptools/identify.json` | Cached answers. Rerunning shows the table again without asking Claude. |
| `riptools/renames.tsv` | Every rename, used by `--undo` |

The only file outside the disc folder is `~/.config/riptools/config.json`, which holds the TMDb key if you saved one.

Files are renamed in place, never overwritten (it refuses if a name is taken), and the macOS `._` file of each video moves with it. Files already named `... - SxxEyy - ...` are skipped on later runs.

## Options

| Option | What it does |
|---|---|
| `--show "Name"` | Show to search for, instead of guessing from the folder name |
| `--show-id N` | Show id in the source in use (the number in its TMDb or TVMaze URL), skips the search |
| `--source S` | `auto` (default: TMDb if a key is set, else TVMaze), `tmdb` or `tvmaze` |
| `--set-tmdb-key` | Save a TMDb key (see *Match Jellyfin's episode numbers*) and exit |
| `--season N` | Only consider that season. Recommended for long-running shows: over 120 episodes, summaries are left out of the prompt. |
| `--dry-run` | Show the table, rename nothing |
| `--yes` | No questions: take the top show match, and rename only if every title is high confidence |
| `--undo` | Reverse the renames in `riptools/renames.tsv` |
| `--redo` | Ignore cached answers and ask again |
| `--all` | Also include files that already look renamed |
| `--window N` | Seconds of the opening to look at (default 240). Raise it for shows with long cold opens. |
| `--model` | `sonnet` (default), `opus`, `haiku`; with `--local`, a model id |
| `--local` / `--local-url` | Use LM Studio instead of Claude (needs a vision model) |
| `--jobs N` | Titles processed in parallel (default 3) |

## Undoing

```bash
riptools identify --undo "/path/to/disc folder"
```

Puts every file back under its original name, removes `extras/` if it's empty, and keeps the log as `riptools/renames.undone-<date>.tsv`.

---

# riptools fixsubs

Fixes OCR mistakes in `.srt` subtitle files. Use it after Subtitle Edit has OCR'd image subtitles (PGS/VobSub). It repairs the typical OCR errors (`1`/`l`/`|` instead of `I`, `rn` instead of `m`, missing apostrophes, lost accents, mangled `¿ ¡`, music notes misread as `J`/`f`/`JS`, and so on) and leaves the dialogue itself alone.

`fixsubs` and `riptools fixsubs` are the same command with the same options; the examples below use the short form.

## Quick start

**One file:**
```bash
fixsubs "/path/to/rips/Movie/Movie.srt"
```
Tip (macOS): type `fixsubs ` (with a trailing space), then drag the `.srt` from Finder into the Terminal window. That pastes the full path with the correct quoting.

**Several specific files** (for example every language for one movie):
```bash
fixsubs "Movie.srt" "Movie Spanish.srt" "Movie French.srt"
```

**Every `.srt` in a folder:**
```bash
fixsubs "/path/to/rips/Movie"
```

**Several folders at once:**
```bash
fixsubs "/path/to/rips/"*/
```

Files are processed one after another. A movie usually takes under a minute per language with Claude.

---

## What it produces

For `Movie.srt`, you end up with:

```
Movie.srt                     ← the FIXED subtitles (same name, so Jellyfin and Subtitle Edit pick it up)
fixsubs/Movie.original.srt    ← your untouched original, byte-for-byte
fixsubs/Movie.fixes.txt       ← a log of every change
```

The original and the log go in a `fixsubs` folder next to the subtitles, so the movie folder only holds the fixed `.srt`. Every subtitle in that folder shares the same `fixsubs` folder.

Older versions put `Movie.original.srt` and `Movie.fixes.txt` right next to `Movie.srt`. Those are still recognised, and they are moved into the `fixsubs` folder the next time you fix that file (for example with `--force`).

The log (`fixsubs/Movie.fixes.txt`) looks like this:
```
1874 cues, 391 fixed, 235 music note(s) restored, 1 rejected, 0 chunk(s) failed

== APPLIED ==  (♪ = music notes restored, ⚠ = whole words added/removed, worth a check)
♪ #16 [00:01:14,740]  "Jf And it makes a fiery ring f" → "♪ And it makes a fiery ring ♪"
#183 [00:17:28,755]  "ll stay." → "I'll stay."
#336 [00:29:45,700]  "-Miss Lew ton--" → "-Miss Lewton--"
⚠ #464 [00:49:15,118]  "...par ti en do le la cara..." → "...por andar echándole la culpa..."
```
- `#183` is the subtitle number and `[00:17:28,755]` is when it appears, so you can jump to it in Subtitle Edit or the video.
- Each line shows the subtitle as it was in the original file and as it is now, even when both the music repair and the AI changed it.
- **♪ lines** had music notes restored (see "Music notes" below).
- **⚠ lines** are fixes that add or remove whole words, usually where the OCR text was badly garbled and the AI had to reconstruct it. These are the ones worth checking.
- **REJECTED** lists fixes the script refused to apply (see the safety checks below). Fix those by hand if needed.
- **FAILED CHUNKS** lists any section the AI couldn't process. That section is left unchanged.

---

## Options

| Option | What it does |
|---|---|
| *(none)* | Fix using Claude Sonnet through Claude Code. This is the normal way to run it. |
| `--force` | Re-fix a file that was already done. It starts again from `fixsubs/Movie.original.srt`, not from the already-fixed file. |
| `--dry-run` | Only writes `fixsubs/Movie.fixes.txt` so you can preview the changes. No files are renamed or changed. |
| `--delete-empty` | Deletes `.srt` files with no subtitle text in them (0 bytes, only blank lines, or timings with no text) instead of fixing them. With `--dry-run` it only lists them. |
| `--no-music` | Skips the automatic music-note repair (see "Music notes" below). The AI still knows about notes. Use it only if the repair ever gets something wrong. |
| `--model opus` | Uses Claude Opus: more careful, but it uses more of your usage limit. |
| `--model haiku` | Uses Claude Haiku: faster and lighter on your usage limit, but less accurate. |
| `--local` | Uses a local model in LM Studio instead of Claude (see below). |
| `--local-url URL` | Server address for `--local` (default `http://localhost:1234/v1`). Works with any OpenAI-compatible server, such as Ollama (`http://localhost:11434/v1`). |
| `--model <id>` *(with `--local`)* | Picks which loaded local model to use. `lms ps` shows the IDs. By default it uses the first chat model the server lists. |
| `--jobs N` | How many chunks are processed at the same time (default 2 for Claude, 1 for local). |
| `--chunk-size N` | Subtitles per AI request (default 150 for Claude, 40 for local). Lower it if a local model struggles. |
| `-h`, `--help` | Shows the built-in help. |

Examples:
```bash
fixsubs --dry-run "Movie.srt"              # preview only
fixsubs --force "Movie.srt"                # redo it
fixsubs --model opus "Movie Spanish.srt"   # extra care for a messy track
fixsubs --local "/path/to/folder"          # offline / save Claude usage
fixsubs --delete-empty "/path/to/folder"   # also remove empty .srt files
```

---

## Using a local model (backup)

1. Open LM Studio and load a chat model. A good choice on this Mac (48 GB) is **Qwen3.6 35B-A3B, 4-bit**.
   - If the model "thinks" before answering, turn that off for speed. In **My Models**, select the model, then open **Inference** and **Prompt Template**, and add `{%- set enable_thinking = false %}` as the first line.
2. Start the server: in LM Studio's **Developer** tab, or with `lms server start`.
3. Run `fixsubs --local <file or folder>`.
4. When you're done: `lms server stop`.

Local models are slower and less accurate than Claude, especially on badly garbled lines. Check the log more carefully when you use one.

---

## How it works

1. **Reads the SRT.** It handles UTF-8 (with or without a BOM), Windows or Mac line endings, and older Western-European encodings.
2. **Works out the language** from the text itself. Non-Latin scripts work too: Japanese was tested, with fixes such as `ソれ` → `それ`, `ちよっと` → `ちょっと` and `ラ一メン` → `ラーメン`. Files must be UTF-8, which is Subtitle Edit's default. A tag in the filename like `Movie.fr.srt`, `Movie.French.srt` or `Movie.pt-BR.forced.srt` is passed along as a hint. Any language works, and Claude applies that language's spelling and punctuation rules.
3. **Splits the file into chunks** of about 150 subtitles. For context, each chunk also includes 5 subtitles on either side, which the AI is not allowed to edit.
4. **Sends only the subtitle text, never the timecodes.** The AI returns only the subtitles it changed. Timing can't be altered: the script verified this on real files by comparing every timecode line.
5. **Instructs the AI strictly** to fix OCR glyph errors only, and never to rephrase, fix grammar, change slang (`gonna`, `ain't`, `pa'`, `chais pas`), translate, or add or remove words.
6. **Repairs music notes first, with fixed rules** (before the AI; see "Music notes" below).
7. **Checks every proposed AI fix before applying it** (the safety checks):
   - It rejects a fix if the number of lines in that subtitle changes.
   - It rejects a fix if the text changed too much (less than 75% similar), because that looks like a rewrite rather than an OCR fix.
     - **Exception for short lines:** a fix that keeps the length the same, swaps at most 2 characters and keeps at least half the line is always allowed. In Japanese and other CJK text, one wrong character is a large share of a short line (`エ場` → `工場`, `力ード` → `カード`), and English has cases like `HI.` → `Hi.`. A full swap such as `猫` → `犬` or `ok` → `no` is still rejected.
   - It keeps the original case of a subtitle's first letter, because sentences often carry over from the previous subtitle (`sorry I'm late`, `...which`). Real OCR fixes like `ll stay` → `I'll stay` still go through.
   - It rejects a fix that removes a music note.
   - It allows fixes that only swap OCR junk for a music note, even on very short lines (`f Say f` → `♪ Say ♪`).
   - It marks ⚠ in the log any fix that adds or removes a whole word.
8. **Writes safely.** The fixed file is written to a temporary file first. Only then is the original moved to `fixsubs/Movie.original.srt` and the fixed file put in its place. If every chunk failed, nothing is renamed.

### Music notes
Subtitle Edit's OCR often misreads the ♪ in song lyrics as letters, for example `Sf Love is a burning thing f` or `JS Bound by wild desire... f`. fixsubs repairs these with fixed rules **before** the AI runs. That makes the repair free, the same every time, and just as good with a local model.

- **What it recognises:**
  - At the start of a line: `J`, `JS`, `Jf`, `Sf`, `S`, `f`, `j`, `J_`, `~`, `#`, `¶`, `£` and similar. These are also recognised after a dialogue dash (`-J`), an `<i>` tag, or a speaker tag (`[singer 1] J`).
  - At the end of a line: `f`, `J`, `Jf`, `Lf`, `Sf`, `S` and similar.
  - A note glued onto the first word (`JA little bit softer now`).
  - A lone note in brackets, the SDH "music playing" marker (`[F5J]`, `[J]`, `[Jf]` → `[♪]`, the brackets are kept). This is always fixed, since a bracket holding only junk like that is never a real sound tag. On *Underworld: Blood Wars* it fixed 45 `[F5J]` cues and touched nothing else in the library.
- **When a line counts as lyrics:** it needs a suspect at **both** the start and the end of the subtitle, or a real ♪ already. A subtitle with only one suspect, such as `could never touch me f`, is only fixed when a confirmed lyric is within 2 subtitles of it. That way a stray `J` or `f` in normal dialogue is never touched. On the test tracks the rules changed nothing (0 false positives).
- **Which note it uses:** whatever the file already uses most (♪ or ♫). It defaults to ♪.
- **What the AI cleans up afterwards:** the odd cases the rules leave, such as `come ond` → `come on ♪`, a note read as `!`, `/ fell` → `I fell` and `1 got` → `I got`.
- **The suspect lists** are `NOTE_START` and `NOTE_END` near the top of the script. If you see a new misread shape, add it there.

Tested on a feature film with several songs: 235 notes were restored across 90 lyric subtitles, with every song line fixed.

### Re-running and skipping
- A file that already has a `.original.srt` (in its `fixsubs` folder, or beside it from an older version) counts as done and is **skipped**. Re-running a folder is safe, and after an interruption it picks up where it left off.
- Files ending in `.original.srt` or `.fixed.srt`, macOS `._` hidden files on external drives, and the `fixsubs` folder itself are ignored when you scan a folder.
- You can also pass `fixsubs/Movie.original.srt` directly. It's treated as `Movie.srt`.

### Usage limits
Every run counts toward your **Claude plan's usage limits**, which reset every few hours. If you hit the limit, the script stops with `Claude usage limit hit; retry later`. Files it already finished are kept, so just run the same command again later.

---

## Undoing a fix

To go back to the original for `Movie.srt`:
```bash
mv "fixsubs/Movie.original.srt" "Movie.srt"
```
(This replaces the fixed version.) You can then delete `fixsubs/Movie.fixes.txt`.

---

## Customising

fixsubs lives in `riptools/fixsubs.py`. Changes take effect immediately, since the commands link to the project folder:
- **`NOTE_START` / `NOTE_END`** list the junk tokens treated as misread music notes at the start or end of a line.
- **`_BRACKET_NOTE_RE`** sets which characters count as junk inside a bracketed note (`[F5J]`). Add any new misread character there.
- **`SYSTEM_PROMPT`** (near the top) holds the instructions the AI follows. If it keeps missing a particular OCR error, or keeps changing something it shouldn't, add an example to the "Fix things like" or "Do NOT" lists.
- **Settings at the top:**
  - `CHUNK_SIZE` and `LOCAL_CHUNK_SIZE`: subtitles per request.
  - `CONTEXT`: neighbouring subtitles sent for context.
  - `MIN_SIMILARITY`: how strict the "changed too much" check is. Lower allows bigger changes.
  - `RETRIES`: attempts per chunk.
  - `LOCAL_URL` (in `riptools/claude.py`): default local server.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `'claude' (Claude Code CLI) not found` | Claude Code isn't installed or isn't on PATH. Check with `which claude`. |
| A chunk says `FAILED` | Usually a temporary hiccup. Run it again with `--force`. That section was left unchanged. |
| `Claude usage limit hit` | Wait for your limit to reset, then rerun. Finished files are kept. |
| `can't reach local server` | Start LM Studio's server (`lms server start`) and load a model. |
| Local model is very slow | It's probably a "thinking" model. Turn thinking off (see above) or use a different model. |
| A file says `already fixed, skipping` | It has a `.original.srt`. Use `--force` to redo it. |
| Jellyfin shows `.original.srt` as an extra subtitle track | Probably an old-style original left beside the movie. Run with `--force` to move it into the `fixsubs` folder, or move it there yourself. |
| Garbled characters in a non-Western language | The file probably isn't UTF-8. Re-save it as UTF-8 in Subtitle Edit and rerun. |
