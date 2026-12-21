# Catchna phone app (Android + iPhone)

One Flutter codebase for both phones. It is a real app (its own screens), not the website in a frame, and it talks
to the same server as the site (`app/main.py`), so there is no second backend:

| Screen | Server API |
| --- | --- |
| Search chat: ask, recommend, compare, checked offers as they arrive, "search more stores", voice input (the phone's own speech recognition), adding to a running search | `POST /api/chat/stream`, `POST /api/more/stream`, `POST /api/chat/steer`, `GET /api/suggestions` |
| Under each result: price history chart, save (on the phone), share, "this result is wrong" | `GET /api/history`, `POST /api/report` |
| Prices tab: the price index by section, brand and size, each product's checked price per store with its history, buying guides | `GET /api/prices`, `/api/prices/{section}[/{facet}]`, `/api/products/{slug}`, `/api/guides/{slug}` |
| Search with a photo (camera or gallery, made small on the phone), look-alikes from the local brands | `POST /api/image`, `/brands?look=` |
| Today's deals (our measured discounts vs the stores' claims, sections, search) | `GET /api/deals` |
| Promo codes (a tab inside the deals screen) | `GET /api/coupons` |
| Complaints & suggestions box, about | `POST /api/feedback` |
| Account: Google sign-in (in the browser), price alerts, followed products, saved chats (shared with the site), delete account | `/app/login`, `/api/auth/app-token`, `/api/me`, `/api/notifications`, `/api/watches`, `/api/chats` |

Store links go through `/go` (click counting + affiliate code) and pictures through `/img`, like on the site.

## Build

GitHub builds it for free on every change to `mobile/` (`.github/workflows/mobile.yml`): an APK to try on an
Android phone (on main also at the `app-latest` release), a Play Store bundle (`.aab`), and an unsigned iPhone build
that proves the iOS side compiles.

Locally: `flutter pub get`, `flutter test`, `flutter run`. The server address is `API_BASE`
(`--dart-define=API_BASE=https://...`), default the Render address.

## Before publishing (needs the owner's accounts)

1. **Google sign-in:** on Android, Google's own account sheet first (Android OAuth client: package
   `com.catchna.app` + SHA-1 of the upload key, same project as the web client). If Google refuses it for any
   reason but the shopper closing it, and always on iPhone, the app opens `/app/login` in the phone's browser (the site's own
   Google button) with the SHA-256 of a secret it keeps, then collects the session with `/api/auth/app-token`.
   (Android's built-in Google sheet refused the app with a correct Android client: "[16] Account reauth failed".)
2. **Google Play:** developer account (25 USD once). Upload `Catchna.aab` from the workflow, signed with the upload
   key (repository secrets `ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`,
   `ANDROID_KEY_PASSWORD`). Privacy policy: `/privacy` on the site.
3. **App Store:** Apple developer account (99 USD a year). Signing can run on GitHub's free macOS runners with the
   Apple certificates as secrets.
4. `com.catchna.app` is the store id (test builds before 2026-12-14 were `com.scoutmm.app`) and can't change after publishing; the shown name (Catchna) can.
