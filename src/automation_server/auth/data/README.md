# auth/data

## `common_passwords.txt`

The bundled password blocklist used by `automation_server.auth.passwords.Passwords.check_policy`
(NIST SP 800-63B-4 §3.1.1.2: new passwords SHALL be checked against a blocklist; the server may be
offline, so the list ships with the package).

- **Source.** Compiled by hand for this project (2026-10-18) from the passwords that public
  "most common passwords" rankings report again and again: number and keyboard runs, `password`
  variants, first names and surnames, sports teams and clubs, cars, animals, food, places, pop
  culture, bands and games, religious words, admin/device default credentials, and well-known long
  phrases. Written from general knowledge of those rankings; **no third-party list file was copied or
  downloaded**, so no external license applies; the file is covered by the project's own license.
- **Format.** One entry per line, UTF-8, case-folded, with spaces, `.`, `_` and `-` removed (the
  policy compares the same "compact" form), sorted. Lines starting with `#` are comments.
- **Size.** About 3,700 entries (architecture §9.1 asks for a top-3000-sized list).

### Why a short list is enough here

The minimum length is 15 characters, so a plain top-N list contributes almost nothing on its own: the
popular top-3000 lists contain essentially no entries that long. The protection comes from the
derived checks in `passwords.py`, which use this list as a source of *fragments*:

1. the whole password (compact, case-folded, leet-normalized) is an entry;
2. an entry plus a predictable affix (a number run, a year, repeated or short padding), e.g.
   `Password123456789`;
3. two entries joined, e.g. `monkeyfootball2024`;
4. repetition (`passwordpassword`, `abcabcabcabcabc`) or three or fewer distinct characters;
5. sequences: number, alphabet and keyboard runs (`1q2w3e4r5t6y7u8i`, `qwertyuiopasdfgh`), also
   walked with repeats (`11112222333344445555`, `aabbccddeeffgghh`) or with shifted symbols
   (`1qaz!QAZ2wsx@WSX`);
6. context words: the username and the product's own words (`automation server`, `control panel`).

Checks 1-5 run on several normalized forms of the password: compact, leet-normalized, with symbols
removed (`Passw0rd!Passw0rd` → `passw0rdpassw0rd`), and letters only when the removed part is
predictable padding (`football2024football` → `footballfootball`).

### Replacing or extending the list

Any one-entry-per-line list works (for example SecLists' `10k-most-common.txt`, MIT License; record
its source and license here if you add it). Entries are normalized on load, so mixed case and
separators are fine. Keep the file small: it is loaded into memory once per process. Short entries
also act as fragments for the "two entries joined" rule, so prefer whole words of 4+ characters.
