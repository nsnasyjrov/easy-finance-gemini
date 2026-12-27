# Security model

## Assets

Bank login state and the dedicated browser profile; imported transaction statements; SQLite data; account metadata; local configuration.

## Trust boundaries

- T-Bank's official website and its pages are external and can change. Playwright is used only to open the official site for a person to authenticate manually.
- The connector process, its local application-data directory, and the user's Windows account are trusted for this prototype. Other processes running as the same Windows user can potentially access files and browser state.
- CSV files are untrusted input. Parsing is strict, values are typed, unknown content is not logged, and database writes use parameterized SQL.
- No bank session or financial records cross into a cloud backend, LLM, MCP server, or telemetry service.

## Controls

- A separate Playwright user-data directory is used; the normal browser profile is never read. Passwords, SMS codes, and tokens are never requested or entered by application code.
- The browser state directory and database live outside the repository. Their paths and contents are git-ignored if redirected into the project.
- Live reads are disabled. `sync` fails closed and cannot issue bank requests. The provider interface has no payment or mutation operations.
- SQLite uses parameterized SQL, transactions, and a unique dedupe key. Decimal is used for money.
- CLI diagnostics avoid printing database rows, source CSV lines, cookies, or session paths' contents. Account display masks identifiers.
- There is no telemetry, background polling, or network access except opening the bank's official website at the user's explicit `auth login` command.

## Residual risks

- A Playwright user-data directory can contain impersonation-capable cookies and local storage. Anyone with access to the Windows account or disk may use it. Treat the machine as sensitive; use Windows account/device encryption and delete the profile through `auth logout` when no longer needed.
- Deleting local profile data does not revoke server-side sessions. Revoke sessions through T-Bank's official session controls if necessary.
- A CSV export contains sensitive financial information and can be malformed or malicious. Import only files obtained from the bank; protect backups and exports.
- Windows ACL hardening and encryption are provided by the operating system/user configuration and are not independently validated by this prototype.
- The current T-Bank retail terms' compatibility with browser automation was not verified. Do not automate navigation/data reads until bank approval or an official retail API is available.
- Session status cannot be determined from local files alone. Existing profiles are reported as `unknown`; no session is called valid until a supported check is verified manually.

