# Changelog

All notable changes to YouTube AI Manager. Versions follow [Semantic Versioning](https://semver.org):
**MAJOR** = changes that need manual steps or break existing config/data, **MINOR** = new features,
**PATCH** = fixes and small tweaks. The installed version: `./ytm.sh version`, the dashboard header, or `GET /api/health`.

## [1.5.0] - 2026-12-20
### Added
- **Typography and new looks for the story beats**: 8 fonts (Anton, Bebas Neue, Archivo Black, DM Serif Display,
  Space Mono, Russo One, Bungee, Permanent Marker; `./ytm.sh fetch-fonts`, also during install / upgrade)
  - titles: `slam` (kinetic words), `decode` (hacker scramble), `marker` (highlighter bars), `split` (sliding halves),
    besides the original `trailer`; stats: `bar` for percentages; quotes: `editorial` serif; alerts: `terminal` window
  - new beat types: `keyword`, `list` (numbered steps), `versus` (A vs B), `lower_third` (source / place / tool) -
    only with words that were actually spoken
  - looks rotate within a video; `video.story.theme` (auto, cinematic, tech, bold, editorial, classic) or `styles`
  - branding: progress bar on Shorts, channel name in long videos, animated SUBSCRIBE end card
- **Picture looks**: colour grades (`video.look`: cinematic, tech, vibrant, warm, noir, clean, none) applied to the
  pictures only, and transitions between scenes (`video.transitions`: dissolves, slides, zooms; `cut` = as before)
- **People in the AI pictures**: `ai_images.people` (often / some / rare / never), `people_context`, and an optional
  recurring `host_character` per channel; realism hints for faces and hands
- `./ytm.sh doctor` checks the typography fonts
### Changed
- Jobs tab, quota card: shows the time left until the YouTube quota resets ("resets in 5 h 12 min (11:00 your
  time)") instead of "resets at midnight Pacific time"; `GET /api/usage` returns `youtube.reset_at`

## [1.4.1] - 2026-12-17
### Changed
- The product is now called **YouTube AI Manager** everywhere (was "YT AI Manager"): dashboard header, browser tab,
  footer, home-screen name ("YouTube AI"), `./ytm.sh version` and doctor, audit log entries, n8n workflow names,
  the HTTPS certificate authority's name (new certificates only), README and docs
- Unchanged on purpose: the install folder `yt-ai-manager`, the `ytm` commands and service names, and the release
  zip layout, so upgrades and existing installs keep working

## [1.4.0] - 2026-11-26
### Added
- **HTTPS** with `./ytm.sh setup-https` (both ways by default; `--lan`, `--tailscale`, `--renew`, `--remove`)
  - home network: your own certificate authority (`data/tls/ca.crt`) signs a certificate for every address of the
    server; the dashboard is on `https://SERVER-IP:8443`, n8n on `https://SERVER-IP:5678`
  - Tailscale: `tailscale serve` publishes the dashboard at `https://<machine>.<tailnet>.ts.net` and n8n on port
    10000 with a Let's Encrypt certificate
  - `http://SERVER-IP:8765` redirects other devices to HTTPS; the server itself (n8n workflows, `./ytm.sh`,
    Tailscale) keeps using `http://127.0.0.1:8765`, so workflows need no change
  - `http://SERVER-IP:8765/ca.crt` to install the certificate authority on phones; Windows via `certutil -user`
  - settings `app.https` (`enabled: auto` = on when the certificate exists, so upgrades keep it)
  - doctor shows the HTTPS state and certificate expiry; the audit log shows the real device address behind Tailscale

## [1.3.1] - 2026-11-26
### Changed
- Jobs tab, Quota utilization: only the summary cards are shown (today's YouTube quota, AI tokens of the last 24 h,
  the last 30 days, average per job); the per-job table, its breakdown and CSV export were removed from the page.
  Usage is still recorded per job and available from `GET /api/usage` and `GET /api/jobs/{id}/usage`

## [1.3.0] - 2026-11-26
### Added
- **Quota utilization** on the Jobs tab: what each job used
  - YouTube Data API quota units per job (videos.insert, thumbnails.set, captions, research and analytics calls)
  - local AI usage per job: calls, prompt tokens, output tokens and AI time (from Ollama's own counts)
  - today's YouTube quota (used / limit, by jobs and outside jobs), AI tokens of the last 24 hours and of 7 / 30 days,
    the average per job kind; tap a job for its breakdown by operation; Export CSV
  - `GET /api/usage` and `GET /api/jobs/{id}/usage`; uses are stored in the new `job_usage` table
  - jobs from before 1.3.0 show no usage; uses outside a job (e.g. `./ytm.sh auth`) still count towards the daily
    quota as before

## [1.2.0] - 2026-11-25
### Added
- **Job notifications**: a notification fades in when a job finishes or fails (what, which video, how long, or
  the error and the step it failed at), fades out by itself (success 6 s, error 12 s; hover keeps it open),
  click it to open the video
- **Job progress** on the Jobs tab: the running job with a progress bar in percent, current step and detail
  ("AI image 3 of 10", "animated clip 2 of 9"), time elapsed and an estimate of the time left; waiting jobs
  and the last finished jobs with their final percentage. `GET /api/jobs` returns `progress`, `progress_stage`,
  `progress_detail`
- **Audit tab** (System audit log): activity, access and update history of the last 30 days
  - activity: dashboard and console actions, jobs started/finished/failed, plus the pipeline's own history
  - access: sign-ins per device and IP address, refused requests with a wrong API key
  - update: app version changes, edits of settings.yaml / channels.yaml / .env (contents are never stored)
  - per-day chart, filters, search (event, IP, video #), Export CSV; `GET /api/audit`
  - older records are deleted automatically (`audit.retention_days: 30`)
- Footer with copyright, developer and a link to the GitHub repository

## [1.1.0] - 2026-11-25
### Added
- **Story beats**: cinematic text animations that follow the narration, on top of the captions
  - the AI picks the key moments and what to show; the word captions step aside while a beat plays
  - `title`: film-trailer headline (blur-in, letter spacing settles, brand-colour sweep, accent line, letterbox in 16:9)
  - `stat`: a number that counts up to the spoken figure, with a label
  - `quote`: a quote card whose words appear in time with the voice
  - `alert`: a security warning (red banner, glitch, shake, blinking WARNING label)
  - `chapter`: long videos, chapter number and title wiping in at every new chapter
  - numbers are never invented: a stat must be spoken in the voice-over, and every beat is placed on the exact
    spoken words (Whisper timing); without the AI simple rules are used (hook title, spoken numbers, warnings)
  - settings `video.story` (on by default for Shorts and long videos); per channel `story: false` or `story: {...}`
  - `beats.json` in each video folder lists what was shown and when; the captions job result shows the count

## [1.0.2] - 2026-11-17
### Fixed
- Scripts are marked executable in git again (a commit from Windows had dropped the flag, so `./install.sh`
  and the GitHub check failed with "Permission denied")
- Clone command in the README and installation guide showed the folder name twice

### Added
- `scripts/check.sh` fails if a script in git is not executable; the GitHub workflow runs it with `bash`
- CONTRIBUTING: how to keep scripts executable when committing from Windows

## [1.0.1] - 2026-11-17
Prepared for publishing on GitHub. No change to how the app works.

### Added
- `LICENSE` (MIT), `THIRD_PARTY_LICENSES.md`, `SECURITY.md`, `CONTRIBUTING.md`
- `.gitignore`, `.gitattributes` (Linux line endings for scripts), `.editorconfig`
- `scripts/check.sh` and a GitHub Actions workflow: syntax, config files, version consistency, secret scan, fast tests
- `scripts/upgrade.sh --in-place` for upgrading a git clone after `git pull`
- Documentation split into `docs/` (installation, configuration, usage, architecture with diagrams, API, testing,
  troubleshooting) with screenshots; new README

### Fixed
- n8n workflows had a fixed `Asia/Dubai` workflow timezone; they now ship as `UTC` and `install.sh` sets the
  machine's timezone when it imports them (existing installs are not affected)
- Extra gap in the "Approve all visible ideas" button label

### Changed
- `config/channels.yaml` is now created from `config/channels.example.yaml` on install and kept out of git
- Default timezone is `UTC`; `install.sh` sets the machine's own timezone (existing installs keep theirs)
- Test data uses neutral names; sandbox-only installer harness (`tests/shell`) removed;
  System tab browser check moved to `tests/live/`
- Old diagrams replaced by Mermaid diagrams in `docs/architecture.md`

## [1.0.0] - 2026-11-17
First production release.

### Production pipeline
- Multi-channel, semi-automatic YouTube production for Shorts and long videos on one GPU (RTX 2070, 8 GB)
- Agents: research, script, voice, media, AI images, AI animation, captions, video, thumbnail, SEO, upload, analytics
- Approval gates per channel (idea, script, final video); scheduled publishing in free slots; YouTube quota tracking
- AI images: SDXL + SDXL-Lightning; own clips (assets/broll) and optional stock footage
- AI animation: LTX-Video 2B turns stills into moving clips (Shorts fully, long videos at key scenes)
- Expressive voice: Chatterbox (emotion strength, optional reference recording), falling back to Piper
- Animated "pop" captions with key-word effects; karaoke and plain styles
- Research across several countries (`trends_geo: "AE, US"`)

### Dashboard
- Review, Pipeline, Channels, Analytics, Jobs and System tabs; mobile-friendly, light and dark mode, Add to Home Screen
- System tab: Task Manager-style live CPU, memory, disk, network and GPU graphs, process lists
- Power controls: Restart app, Restart server, Shut down
- Video download buttons; thumbnail refusals explained in the video's History

### Operations
- Ubuntu installer, `scripts/upgrade.sh`, systemd services, n8n 2.x workflows (schedules, alerts, watchdog, digest)
- Low idle memory: video production runs in its own short-lived process
- `./ytm.sh doctor` health check; self-test suite in `tests/`
