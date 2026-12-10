# ScoutMM phone app (Android + iPhone)

One Flutter codebase for both phones. It is a real app (its own screens), not the website in a frame, and it talks
to the same server as the site (`app/main.py`), so there is no second backend:

| Screen | Server API |
| --- | --- |
| Search chat: ask, recommend, compare, checked offers as they arrive, "search more stores" | `POST /api/chat/stream`, `POST /api/more/stream`, `GET /api/suggestions` |
| Today's deals (our measured discounts vs the stores' claims, sections, search) | `GET /api/deals` |
| Promo codes | `GET /api/coupons` |
| Account: Google sign-in, price alerts, followed products, saved chats (shared with the site), delete account | `/api/auth/google`, `/api/me`, `/api/notifications`, `/api/watches`, `/api/chats` |

Store links go through `/go` (click counting + affiliate code) and pictures through `/img`, like on the site.

## Build

GitHub builds it for free on every change to `mobile/` (`.github/workflows/mobile.yml`): an APK to try on an
Android phone (on main also at the `app-latest` release), a Play Store bundle (`.aab`), and an unsigned iPhone build
that proves the iOS side compiles.

Locally: `flutter pub get`, `flutter test`, `flutter run`. The server address is `API_BASE`
(`--dart-define=API_BASE=https://...`), default the Render address.

## Before publishing (needs the owner's accounts)

1. **Google sign-in on Android:** Google Cloud console, same project as the site's sign-in -> Credentials ->
   Create OAuth client ID -> Android, package `com.scoutmm.app`, SHA-1 of the upload key
   (`keytool -list -v -keystore upload.jks`) and, once on Play, of Play's app signing key. The app sends the site's
   web client id as `serverClientId`, so the server accepts its token as is.
2. **Google Play:** developer account (25 USD once). Upload `ScoutMM.aab` from the workflow, signed with the upload
   key (repository secrets `ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`,
   `ANDROID_KEY_PASSWORD`). Privacy policy: `/privacy` on the site.
3. **App Store:** Apple developer account (99 USD a year). iOS Google client id -> build with
   `--dart-define=GOOGLE_IOS_CLIENT_ID=...` and add its reversed id as a URL scheme plus `GIDClientID` in
   `ios/Runner/Info.plist`. Signing can run on GitHub's free macOS runners with the Apple certificates as secrets.
4. `com.scoutmm.app` is the store id and can't change after publishing; the shown name (ScoutMM) can.
