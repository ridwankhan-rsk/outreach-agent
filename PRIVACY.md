# Privacy Policy

**Outreach Agent** is a personal, single-user tool. Its source code is published at
https://github.com/ridwankhan-rsk/outreach-agent. It is not a service offered to the public, and
it has one user: the person who runs it on their own computer with their own Google account.

## What the app accesses
When its owner signs in with Google, the app asks for two permissions on that Google account:

- **Send email** (`gmail.send`): to send the owner's outreach emails.
- **Read email** (`gmail.readonly`): to find replies to those emails and to detect bounces.

It cannot delete or modify mail, and it does not access contacts, files or any other Google data.

## Where data goes
- **On the owner's computer only:** the Google sign-in token is kept in the macOS Keychain. Sent
  emails, replies and lead details are kept in a local database. Nothing is uploaded to a server
  run by the app's author, because there is none.
- **Anthropic API:** to write an email, or to sort a reply into "needs a response", "decline" and
  so on, the text of that email or reply and the related lead details are sent to the Anthropic API
  under the owner's own account. Anthropic's terms and privacy policy apply to that processing.
- **Nowhere else.** Data is not sold, shared with other parties, used for advertising, or used to
  build or train any model by this app.

## Google API data
The app's use of information received from Google APIs adheres to the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
including the Limited Use requirements. Gmail data is used only to send the owner's own emails
and to show the owner replies to them.

## Retention and deletion
Data stays on the owner's computer until the owner deletes it (the `~/.outreach-agent` folder and
the Keychain entry). Access can also be revoked at any time at
https://myaccount.google.com/permissions.

## Contact
Questions can be raised as an issue at https://github.com/ridwankhan-rsk/outreach-agent/issues.

*Last updated: December 1, 2026.*
