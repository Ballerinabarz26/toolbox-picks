# YouTube Shorts add-on: setup and research notes

Research checked December 10, 2026 against the official pages linked below. Re-check before relying on a
number; these programs change.

## The one thing to know first

**An API key cannot upload to YouTube. Uploading needs a one-time Google sign-in (OAuth 2.0) as the channel
owner to get a refresh token.** Service accounts don't work for YouTube channels either. So `YOUTUBE_API_KEY`
is optional here (only a read-only channel check); the secrets that matter are `YOUTUBE_CLIENT_ID`,
`YOUTUBE_CLIENT_SECRET` and `YOUTUBE_REFRESH_TOKEN`.
- Google: [Implement authorization](https://developers.google.com/youtube/v3/guides/authentication) says OAuth 2.0 is
  required for requests that insert, update or delete resources; API keys are for public data only.
- Google: [OAuth 2.0 for service accounts / YouTube errors](https://developers.google.com/youtube/v3/docs/errors) and
  Google's auth guide state the YouTube Data API does not support the service-account flow (error `NoLinkedYouTubeAccount`).
  I could confirm this on Google's docs through secondary summaries; I did not find a single current sentence on the
  official pages I fetched, so treat "service accounts unsupported" as long-standing documented behavior.
- [videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert) accepts scopes `youtube.upload`,
  `youtube`, `youtube.force-ssl`, `youtubepartner`. We use `youtube.upload` (+ `youtube.readonly` for the channel-ID check).

## What was added

| File | What it does |
| --- | --- |
| `youtube_shorts.py` | Picks a product from the queue, renders the Short, uploads it. **Dry run by default; `--live` required.** |
| `get_youtube_token.py` | One-time local helper that opens a Google sign-in and saves your refresh token. |
| `test_youtube_shorts.py` | Tests with mocks (no network). `run_all_tests.sh` runs them together with `test_bot.py`. |
| `.github/workflows/run-shorts.yml` | Runs after "Run Compliant Affiliate Bot" succeeds. **Off until `SHORTS_ENABLED=true`.** |
| `requirements-shorts.txt`, `.env.example`, `.gitignore` | Dependencies, placeholder settings (YouTube section added), ignores for videos/tokens. |

How it behaves: tracks its own uploads in a new table `youtube_shorts_log` (does not touch Telegram's `status` or
`last_posted_at`); prefers the item Telegram posted most recently; uses the matching blog post (found by ASIN / search
query in the post's Amazon link) for 3-5 key points, otherwise the queue commentary; 1080x1920 H.264, about 40 s,
key points need a matching blog post for the full 3-5 slides (a queue row with only a one-sentence commentary and no post gives 1-2 points, and the script warns); silent by default (optional `SHORTS_TTS_COMMAND` voice-over hook); all text goes through `sanitize_no_price_text` and
`bot.validate`, so no dollar amounts, no link shorteners, full tagged amazon.com URL in the description. The upload sets
`selfDeclaredMadeForKids=false`, `privacyStatus` (default `private`) and the paid-promotion flag
(`paidProductPlacementDetails.hasPaidProductPlacement=true`). Live mode refuses to run without credentials and refuses
to upload if the signed-in channel doesn't match `YOUTUBE_CHANNEL_ID`. Secrets are masked in logs.

## (a) Ways to generate the video

| Option | Pros | Cons | Cost |
| --- | --- | --- | --- |
| **Pillow slides + FFmpeg (used here)** | Free, deterministic, runs on a GitHub runner, no third-party account, full control over the `#ad` text on every slide | Plain look; no product photos or stock footage | $0 (Actions minutes; public repos are free) |
| MoviePy scripts | Easy Python API for transitions/animation | Slower, heavier, wraps FFmpeg anyway | $0 |
| Hosted text-to-video / slideshow APIs | Nicer visuals, stock clips, AI voices | Paid, extra secrets and terms; AI footage may need YouTube's altered/synthetic disclosure; you must still add the disclosures yourself | Typically per-minute or subscription pricing; check each vendor |
| TTS voice-over (optional hook) | Accessible; FTC says disclosures work best in both audio and video | A synthetic voice is "synthetic media"; check YouTube's altered/synthetic setting (`status.containsSyntheticMedia`) | Free local engines (e.g. espeak-ng) or paid cloud voices |

Deliberately **not** done: scraping Amazon product images. Amazon's program policies limit use of Amazon content/images to
what the Creators API / PA-API provides, and don't allow scraping; slides are text only.
([Associates Program Policies](https://affiliate-program.amazon.com/help/operating/policies/))

## (b) YouTube Data API v3 requirements

1. **Google Cloud project** at [console.cloud.google.com](https://console.cloud.google.com/) and **enable "YouTube Data API v3"**.
2. **OAuth consent screen** (External). Add the scopes `youtube.upload` and `youtube.readonly`. Add your Google account as a test user while setting up.
3. **Create an OAuth client ID, type "Desktop app"**; note the client ID and secret.
4. **Publish the app ("In production").** While publishing status is *Testing*, Google issues refresh tokens that **expire after 7 days**
   ([Google Cloud Help: Manage App Audience](https://support.google.com/cloud/answer/15549945),
   [OAuth 2.0 refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)).
   A published but unverified app shows a "Google hasn't verified this app" warning and is limited to 100 users, which is fine for
   your own single account (click Advanced, then continue). Verification is only needed if other people will sign in.
5. **Run `get_youtube_token.py` once** on your own computer, sign in as the channel owner, and store the printed values as GitHub secrets.
6. **Channel**: the Google account needs a YouTube channel (error `youtubeSignupRequired` if not). Find the channel ID (`UC...`) in
   YouTube Studio > Settings > Channel > Advanced settings. Phone verification may be needed for some channel features; check YouTube Studio.

**Quota.** Google's current docs put `videos.insert` in its own bucket: **1 unit per call, default limit 100 uploads per day per project**,
separate from the 10,000 units/day for other endpoints; resets at midnight Pacific
([Quota calculator](https://developers.google.com/youtube/v3/determine_quota_cost),
[videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert)). This pipeline makes 1 upload per run. Older guides quoted 1,600 units per upload; that no longer matches Google's docs.

**The "private until audited" lock is no longer in effect (verified).** From July 28, 2020, uploads from unverified API projects created after that date
were locked private until a compliance audit. Google's revision history now says: *"Videos uploaded through the `videos.insert` method from unverified API
projects are no longer restricted to private viewing mode. This change reverses the policy announced on July 28, 2020"*
([revision history](https://developers.google.com/youtube/v3/revision_history), entry dated Nov 2, 2026 per Google's issue-tracker reply).
The [upload guide](https://developers.google.com/youtube/v3/guides/uploading_a_video) (updated Nov 23, 2026) says an API Compliance Audit is not needed
for `public` or `unlisted` uploads, and Google confirmed in [issue 572902667](https://issuetracker.google.com/issues/572902667) that the older banner/summary text was stale.
Caveat: a few Google pages were inconsistent until early November 2026, so **upload one test video as `private` or `unlisted`** and check it in YouTube Studio before switching to public.
Note `privacyStatus` defaults to `public` if omitted; this script always sends one (default `private`).

**How Shorts are detected.** A video uploaded after Oct 15, 2024 that is **square or vertical and up to 3 minutes** is categorized as a Short
([YouTube Help: three-minute Shorts](https://support.google.com/youtube/answer/15424877),
[Upload Shorts](https://support.google.com/youtube/answer/12779649)). `#Shorts` in the title isn't required by those pages, but we include it (harmless, and
you asked for it). Ours are 1080x1920 and ~40 s. Title max 100 characters.

**Altered/synthetic content.** The API has `status.containsSyntheticMedia` for realistic altered or synthetic content; our slides don't need it, but set it if you add a realistic AI voice or footage.

## (c) Amazon Associates rules for video (and why the Shorts look the way they do)

- **Disclosure.** "As an Amazon Associate I earn from qualifying purchases." must be clearly and prominently stated wherever you use Special Links
  ([Operating Agreement §5](https://affiliate-program.amazon.com/help/operating/agreement)). The Short shows it on the last slide, and the
  description starts with it, followed by `#ad`.
- **FTC.** Disclosures for a video should be **in the video, not only in the description**, in simple terms such as "ad", and not buried in a hashtag
  group or only at the end of a video ([FTC Disclosures 101](https://www.govinfo.gov/content/pkg/GOVPUB-FT-PURL-gpo138649/pdf/GOVPUB-FT-PURL-gpo138649.pdf)).
  So every slide carries a `#ad` badge, the final slide has the full sentence, and the description opens with it. If you ever add a voice-over, say "ad" aloud too.
- **YouTube paid promotion.** YouTube requires telling it about sponsorships, endorsements or other commercial relationships via the paid-promotion setting
  ([YouTube Help](https://support.google.com/youtube/answer/154235)). The API field is `paidProductPlacementDetails.hasPaidProductPlacement`, which we set to `true`
  (Google's Nov 16, 2026 change means it no longer defaults to false; it's unset if omitted). I did not find YouTube text that says affiliate links specifically require the checkbox; it is
  conservative and puts the "Includes paid promotion" label on the video. Turn it off in `build_video_body()` if you decide otherwise.
- **No prices.** Prices and availability may be shown only if Amazon serves the link that displays them, or you get them from the Creators API / PA-API
  ([Program Policies](https://affiliate-program.amazon.com/help/operating/policies/)). The Short uses no dollar amounts (they're stripped and blocked by validation).
- **Links.** Use your tag (`tag=midnight-garage-20`); "you must not use a link shortening service in a manner that makes it unclear that you are linking to an Amazon Site"
  ([Linking Requirements](https://affiliate-program.amazon.com/help/operating/linking/)). We use the full amazon.com URL in the description and on screen.
- **Sites list.** The Participation Requirements say you must identify your Site(s) and keep the account information accurate
  ([Program Policies](https://affiliate-program.amazon.com/help/operating/policies/)). Add your YouTube channel URL to your Associates account (Account Settings; exact menu names vary, so look for where websites/apps are listed) **before** the Short goes public. I could not open Associates Central's signed-in pages to confirm the exact menu path.
- **Original content.** Sites need original content with significant commentary or transformation; our points come from your own blog posts/commentary.
- **No fake reviews, no misusing Amazon content.** Don't use Amazon customer reviews or star ratings unless obtained through the API; don't say a product is "reviewed/tested" if it wasn't; don't imply Amazon endorses or sponsors you (Operating Agreement §5).
- **Don't hide the sponsor relationship** and don't buy through your own links (Program Policies).

## Manual checklist for Santina (nothing here happens automatically)

1. [ ] Make sure the Google account you use has a YouTube channel; copy the **channel ID** (`UC...`) from YouTube Studio > Settings > Channel > Advanced settings.
2. [ ] Google Cloud Console: create a project, **enable YouTube Data API v3**.
3. [ ] OAuth consent screen: External, add scopes `youtube.upload` + `youtube.readonly`, **Publish app (In production)** so the token doesn't expire in 7 days.
4. [ ] Credentials: **Create OAuth client ID > Desktop app**; download `client_secret.json`. (Optional: **Create API key**, restrict it to YouTube Data API v3.)
5. [ ] On your own computer: `pip install -r requirements-shorts.txt` then `python get_youtube_token.py --client-secrets client_secret.json`. Sign in as the channel owner (click Advanced > continue past the "unverified" warning). It saves `youtube_refresh_token.txt`. Don't commit it or paste it into chat.
6. [ ] GitHub repo > Settings > Secrets and variables > Actions > **Secrets**: `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN`, `YOUTUBE_CHANNEL_ID`, and (optional) `YOUTUBE_API_KEY`. `AMAZON_PARTNER_TAG` is already there from the Telegram bot.
7. [ ] Add your **YouTube channel as a site** in Amazon Associates Central.
8. [ ] Test once by hand: Actions tab > "Run YouTube Shorts Pipeline" > Run workflow (needs `SHORTS_ENABLED = true` first), with privacy left at `private`. Open YouTube Studio, watch the Short, confirm the paid-promotion label and description.
9. [ ] Only then: Variables tab > `YOUTUBE_PRIVACY_STATUS` = `unlisted` or `public`. To turn automation off at any time, delete or set `SHORTS_ENABLED` to anything but `true`.
10. [ ] Check the date next to your refresh token every few months; if uploads start failing with `invalid_grant`, rerun step 5 and replace the secret.

Optional local test (no upload): `python youtube_shorts.py` renders `shorts_out/short_<id>.mp4` and prints the title/description. Needs `ffmpeg` installed.
