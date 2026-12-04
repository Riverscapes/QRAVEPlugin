## 2.0.8 ***(unreleased)***

### Added
- **Tools ▸ Diagnose Connection to Data Exchange…** — runs a graded set of network checks (DNS, TCP, TLS certificate, Auth0 discovery, OAuth callback endpoint, Data Exchange GraphQL, upload endpoint) and writes a report you can copy to the clipboard or save to a file and send to support. The report leads with a likely cause, and its header records the versions (QGIS, plugin, Python, Qt, requests, urllib3, certifi) plus the CA bundle in use, so a failure can be diagnosed without a screen share.
- Corporate TLS interception is now worked around automatically. Many enterprise networks re-sign HTTPS traffic with their own CA; Python's `requests` trusts only `certifi`, so *every* Data Exchange call failed even though the browser and QGIS worked. On startup the plugin now merges `certifi`'s CAs with this machine's own trust store into a bundle and points `requests` at it. Four readers are used, because no single one covers every platform: the Windows ROOT/CA stores and OpenSSL's default paths (both via `ssl.create_default_context()`), the macOS system keychains (macOS keeps its roots in the Keychain and does **not** populate OpenSSL's default paths, so the `ssl` reader alone finds nothing on a Mac), and the distribution's CA bundle files (`/etc/ssl/certs/ca-certificates.crt` and friends, for Linux builds or sandboxes where OpenSSL's default paths are missing). On a build with no readable `certifi` at all — some Linux QGIS packages ship none — an operating-system-only bundle is installed rather than nothing. If a bundle is already set via `REQUESTS_CA_BUNDLE`, that wins and nothing is changed. Failures here are logged and never block startup.
- Network checks that connect directly (DNS, TLS, S3 egress, extra URL) now say so when a proxy is configured, because on a proxy-only network they fail while the plugin works through the proxy; and a `407 Proxy Authentication Required` is named on every affected check, with the workaround. The Qt check reports how many CAs Qt itself trusts, which is how a Linux machine missing `ca-certificates` becomes visible.
- The diagnostics report includes a **Python trust store** check (which bundle is used, how many CAs came from where, and the names of the added issuers).

### Fixed
- **Login no longer appears to time out at 5 minutes on a network that blocks it.** A TLS certificate failure during the OAuth callback poll was logged at debug level and swallowed, so the login sat there until the deadline and then reported a *timeout* — the wrong problem entirely. Certificate-verification errors now fail immediately with the reason, transport errors are logged (first one, then about once a minute), repeated TLS failures give up after a few attempts, and the deadline message carries the last error and points at the diagnostics tool.
- Token exchange failures are now reported instead of disappearing silently.
- **Failed uploads no longer report success.** When one or more file uploads failed, the queue still emitted its completion signal, so the upload dialog finalised the project as if everything had transferred; failures are now tracked per task and surfaced, and a failed queue reports failure.
- The upload dialog no longer reports a false timeout when the server is still legitimately processing a large upload; it warns first and keeps waiting, and only then reports "still processing server-side" with a link to the project. Failures raised by the upload queue are now shown.
- **The diagnostics tool now recognises a `REQUESTS_CA_BUNDLE` that cannot be read**, instead of blaming the network for it. `requests` prefers that variable over every other CA list, so when it points at a missing, unreadable or certificate-less file every API call fails with `Could not find a suitable TLS CA certificate bundle` — while DNS and the raw TLS checks pass, because they do not use that variable. The report previously passed the "Python trust store" check in that state and advised the reader to look at the proxy or firewall. Now the check fails with the variable name and the reason, the report leads with it as the likely cause, the environment header says `UNREADABLE` rather than "-1 roots, -1 bytes", and the TLS checks no longer claim `requests` will fall back to certifi when it will not. A broken override is still never replaced — silently substituting a bundle would hide the misconfiguration rather than surface it.

### Changed
- Diagnostics wording: the Qt/QGIS stack check reads a working HTTP response as success rather than as a transport error, the Auth0 check no longer blames the browser for a fault that is Python-only, and the report states the OS trust store actually read.
- The TLS/egress checks now verify with the CA list `requests` will really use, rather than a bare `ssl.create_default_context()`. The old wording called the latter "the operating system trust store", which is only true on Windows and Linux: on macOS it omits the Keychain roots, so a host the plugin could reach was reported as unverifiable and the reader was sent after the wrong problem. When the two lists disagree, that difference is now reported as the finding.
- A stale `certifi` is reported as information rather than a warning once the trust merge is in effect, since the merge is the fix for exactly that problem. (QGIS 3.42 ships `certifi` 2020.04.05.1 — about 80 months old — on every platform, which is what the first Mac report was showing.)
- Verified on both plugin targets: QGIS 3.42.1 / Python 3.9.5 / Qt 5.15 and QGIS 4 (4.5.0-Master) / Python 3.12.11 / Qt 6.11, including a full run of the diagnostics dialog on each.

## 2.0.7 ***(October 21, 2026)***

### Fixed
- Uploader now shows login errors inline in the login status area instead of hiding them behind the "More..." button, matching the downloader's pattern #259
- Upload status no longer resets the progress bar to 0% after upload completes; the Step 3 header label now reflects the current state (Uploading / Upload Status / Upload Complete) #258
- Uploader no longer hangs when the Data Exchange project has been deleted; it transitions to a usable state where the user can upload as a new project #257
- Upload validation errors now show the first error message in the summary instead of a generic "Project is not valid" #227
- Upload failure dialog now surfaces the server-side error message(s) directly instead of a generic "check the logs" message #227
- GraphQL errors now show concise, human-readable messages instead of a raw JSON response dump
- Project tree now uses the current name from `project.rs.xml` when reloading, so name changes on disk are reflected without restarting QGIS #183
- Fixed login failures during token refresh ("Error refreshing token") caused by an invalid `QgsTask` method name; the auth poll now also exits promptly when the user cancels
- Fixed a startup crash (JSONDecodeError "Expecting value: line 1 column 1") when `resources/index.json` was left empty by an interrupted download. Resource downloads are now written atomically (temp file + `os.replace`), so a failed or interrupted download can never truncate the destination; a corrupt/empty digest is reset and re-downloaded on the next startup instead of crashing the sync

### Changed
- The upload form's Reset button now forces a genuinely fresh Auth0 login by clearing the shared session token, so you can sign in as a different account; stale profile/project info is cleared while the new login is pending
- The organization dropdown now handles the "no organizations" case gracefully instead of showing an empty selection
- Removed the legacy localhost-port auth error path — the server-side callback flow from 2.0.6 never raises it (the `GraphQLAPIPortError` class itself is retained for backwards compatibility)
- The 5-minute server-side auth poll now checks task cancellation, so cancelling the operation aborts the poll immediately
- Internal: full `ruff` lint + format pass across the codebase; test suite hardened with QgsTask cancellation-wiring tests and atomic-download tests

## 2.0.6 ***(October 14, 2026)***

### Added
- Server-side OAuth callback polling for Data Exchange authentication. Instead of requiring a local HTTP server on port 4721 to receive the Auth0 callback, the browser now redirects to the Data Exchange server, which parks the authorization code in DynamoDB keyed by a nonce. The plugin polls `<base>/auth/poll/<nonce>` until the code appears. This resolves authentication failures for users behind corporate firewalls, proxies, or VPNs that block loopback ports.

### Changed
- `GraphQLAPI._refresh_token()` now uses server-side callback via nonce-based polling (`_poll_for_auth_code`) instead of starting a local `ThreadingHTTPServer` (`_wait_for_auth_code` removed).
- Nonce generated via `secrets.token_urlsafe(32)` for server-side format compliance (base64url charset only).
- Removed unused imports: `BaseHTTPRequestHandler`, `ThreadingHTTPServer`, `socket`, `QUrlQuery`, `traceback`.
- `GraphQLAPIPortError` class retained for backwards compatibility.

## 2.0.5 ***(July 22, 2026)***

### Fixed
- Fix a bug where existing projects can't be updated #254

## 2.0.3 ***(June 2, 2026)***

### Fixed
- Bug preventing telemetry files from being included in the plugin deployment.

## 2.0.1 ***(May 20, 2026)***

### Security

This is a security hotfix to address several Bandit-reported issues in the codebase. The following changes were made:

- Replaced `xml.etree.ElementTree.fromstring` with `lxml.etree.fromstring` for parsing remote WMS capabilities XML. `lxml` disables external entity resolution by default, preventing XXE injection attacks. Resolves Bandit B314.
- Added `timeout=30` to `requests.get` call in `DataExchangeAPI` file download. Resolves Bandit B113.
- Added `timeout=60` to streaming `requests.get` call in `Downloader`. Resolves Bandit B113.
- Added URL scheme validation in `Telemetry` before calling `urlopen` — only `http` and `https` schemes are permitted, preventing use of `file://` or custom schemes. Resolves Bandit B310.
- `hashlib.md5()` in file integrity / ETag calculation now passes `usedforsecurity=False` to explicitly indicate non-cryptographic use and satisfy FIPS-mode Python environments. Resolves Bandit B324.

## 2.0.0 ***(May 20, 2026)***

The major feature of 2.0 is support for QGIS 4.0 which runs on Qt6 and Python 3.12. In addition to the necessary changes for QGIS 4.0, this release also includes a number of new features and bug fixes to improve the overall user experience.

### Added
- Recent Projects Menu with separate local and remote entries #199
- Add Project Bounds to Map #233
- Downloader now fetches `project.rs.xml` first for faster project availability #236
- Placeholder empty node for projects that failed to load #48
- Icons in Recent Projects menu to distinguish local vs. remote projects
- Dark mode capable software feature icons
- `Desktop.ini` ignored by uploader by default #241

### Fixed
- Five Windows-specific bugs from issue #245:
  - Broken/missing project path dialog now deferred so it no longer blocks QGIS project load
  - Expand/Collapse All now scopes correctly to the selected project instead of all projects
  - Metadata URLs are now clickable (replaced `QTextEdit` with `QTextBrowser`)
  - Telemetry opt-out checkbox no longer resets to checked on every open
  - Remote projects no longer appear as blank entries in the Recent Projects menu
- `RemoteProject` missing `has_bounds_layer` / `bounds_path` attributes causing right-click crash #246
- Port conflict check added to fix startup issue #235
- Upload dialog refreshes correctly after a failure #230
- Floating error button on project upload failure
- Better error message when a remote project cannot be found
- Context menu on broken/invalid project nodes
- Bug when closing an invalid project
- Remote recent project failing to reopen
- Expanding NAIP plus basemap crashes QGIS #105
- Repeater not respecting `collapsed` attribute #188
- Layer addition bug after project reload
- Remote layers now distinguished with a suffix #219
- Pagination of files updated to match DEX API changes

### Changed
- Telemetry improvements and more robust event tracking
- Code cleanup and upgraded linting across the codebase
- Various compatibility fixes from cross-platform testing

## 1.1.1 ***(January 23, 2026)***

### Added
- Tile layers now zoom to extent and new context menu option for projects #209
- Adding more explicit zooming logic on project load #215

### Fixed
- Putting the upload controls into a scrollable window fixes #210
- Fixed metadata persistence #212
- Reworked the tree parsing to avoid duplicate items and infinite loops #211
- Better metadata type handling #213
- Added better Mapbox styling. Colours still wrong for point layers #214

## 1.1.0 ***(January 12, 2026)***

### Added
- **Remote Project Support**: Browse and interact with projects directly from the Riverscapes Data Exchange without local files.
- **Improved Download Workflow**: Selective file downloads, etag-based update detection, and a new progress-tracked multi-step UI.
- **WebTiles & Vector Tiles**: Full support for remote tile services including Mapbox GL symbology for vector layers.
- **Authentication Persistence**: Remembered Riverscapes login to minimize browser popups.
- **UI State Persistence**: Dock height and visibility are now preserved across sessions.

### Changed
- **Redesigned Project Upload**: Updated multi-step workflow for better usability and consistency.
- **Enhanced Threading**: Implemented thread locking to prevent collisions on asynchronous calls.
- **Cleaner Dock Lifecycle**: Improved dock window management to prevent duplicates during plugin reloads.
- **Dependency Update**: Updated `rsxml` to `2.2.1` for improved etag support #121.

## 1.0.6 ***(December 17, 2025)***

### Added
- Allow user to fix broken or moved rs project reference when opening qgz #182
- Add user setting for dock widget (Project Explorer and Metadata Panels) location #185, #49
- Add Layer description to Metadata dock widget #174
- Add Local folder for Business Logic Search #191

### Fixed
- Fixed bug in rendering BL transparency
- Expanding NAIP plus basemap crashes QGIS #105
- Metadata popup for hyperlinks ignores user input #170
- Metadata panel should clear when unload projects #192
- QGiS crashes on Project Close #140

### Changed
- Icons Updated
- Rename MetaData as Metadata in context menus
- Include a Try/Catch within Close All #184
- QViewer About Dialog changes #195


## 1.0.5 ***(October 3, 2025)***

### Changed
- Single drop down toolbar menu for viewer #186


## 1.0.4 ***(September 4, 2025)***

### Fixed
- Fix for context menu crashes #163
- Safely handle Topo TIN data types #137

### Added
- Project Bounds XML Generator #138
- Add Browse Data Exchange Projects in this Area #180


## 1.0.3 ***(April 04, 2025)***

### Fixed
- Fixed netsync issue casuing QGiS crash #162
- Restructured how plugin tracks loaded projects to fix QGiS crash #135

## 1.0.2 ***(March 20, 2025)***

### Changed
- Sync QRiS protocol library xml files in resources
- Changed outdated reference to Rave in metadata #159

## 1.0.1 ***(February 24, 2025)***

### Fixed
- Fixing QGIS crash issue. #141


## 1.0.0 ***(October 11, 2024)***

### Changed
- Remove Experimental Tag


## 0.9.5 ***(October 11, 2024)***

### Fixed
- Project uploader using wrong organization ownership #132


## 0.9.4 ***(September 9, 2024)***

### Added
- License agreement for the plugin

### Changed
- RSXML Module updated to version 2.0.6
- Warehouse renamed to Data Exchange #129

## 0.9.3 ***(June 19, 2024)***

### Added
- Include QRiS metric definitions in the resources sync.


## 0.9.2 ***(April 26, 2024)***

### Added
- Project Data Exchange Uploader

### Fixed
- Close All Projects Throws Error #107
- Better Business logic handling
- Message bar was not showing up #123
- GraphQL files not being included in the deploy #117

### Changed
- Removed additional "QRAVE" references

## 0.9.1 ***(March 27, 2024)***

### Fixed
- Bug with "Show Basemaps in Project Tree" checkbox throwing error
- Bug when adding Basemaps to versions of QGIS < 3.28
- View in Warehouse button menu item now working properly with new Riverscapes Projects version

### Changed
- removed lingering references to QRAVE
- Updated urls to riverscapes.net
- Update Settings window title

## 0.9.0 ***(December 15, 2023)***

* Refresh QRAVE as Riverscapes Viewer
* logo and icon changes

## 0.8.1 ***(March 24, 2023)***

* Add framework for QRiS integration
* Support for relative paths in project XML

## 0.5.1 ***(June 1, 2021)***

* Hotfix patch to allow for some new Riverscapes functionality

## 0.5.0 ***(June 1, 2021)***

### New Features

* [Update to support more basemap Types (XYZ and TMS)](https://github.com/Riverscapes/QRAVEPlugin/issues/21)
* [Adding the ability to opt-out of automatic updates](https://github.com/Riverscapes/QRAVEPlugin/issues/23)

### Bug Fixes

* [Failing gracefully when the project XML doesn't conform to the latest version](https://github.com/Riverscapes/QRAVEPlugin/issues/28)
* [Empty tree branches don't cause crashes anymore](https://github.com/Riverscapes/QRAVEPlugin/issues/15)
* [Raster transparencies now work correctly](https://github.com/Riverscapes/QRAVEPlugin/issues/22)
* [...lots of little annoying bugs](https://github.com/Riverscapes/QRAVEPlugin/issues/18)


## 0.4.0 ***(May 13, 2021)***

* [Fixed a blocking bug that prevented working on QGIS Versions less than 3.18](https://github.com/Riverscapes/QRAVEPlugin/issues/16)
* [Fixed an issue where layers with the same name in different projects cannot be added to the map](https://github.com/Riverscapes/QRAVEPlugin/issues/14)
* [Fixed: Project-level "Add all to map" broken #13](https://github.com/Riverscapes/QRAVEPlugin/issues/13)
* [Regression: Transparency issue fixed and Vectors now supported](https://github.com/Riverscapes/QRAVEPlugin/issues/2)
* Misc problems and code cleanups.

## 0.3.0 ***(May 10, 2021)***

* [Fixed the about screen regression issue](https://github.com/Riverscapes/QRAVEPlugin/issues/11)
* Optimization of unnecessarily large graphics to reduce overall plugin size. (7Mb --> 542Kb)
* Fixed several small OSX-only bugs and provided a development environment that is usable on that OS.


## 0.2.0 ***(May 4, 2021)***

### Bug Fixes

* [Respect the "collapsed" attribute in the business logic](https://github.com/Riverscapes/QRAVEPlugin/issues/8)
* [Metadata.txt version not updating on plugin build.](https://github.com/Riverscapes/QRAVEPlugin/issues/7)
* [Acknowledgements Not Updating](https://github.com/Riverscapes/QRAVEPlugin/issues/6)
* [Toolbar Icons Disabled upon first install](https://github.com/Riverscapes/QRAVEPlugin/issues/5)
* [Symbology qml not loading correctly](https://github.com/Riverscapes/QRAVEPlugin/issues/4)
* [Multiple projects open at once](https://github.com/Riverscapes/QRAVEPlugin/issues/3)
* [Support transparency attribute](https://github.com/Riverscapes/QRAVEPlugin/issues/2)


## 0.0.1

First version. Everything is new.
