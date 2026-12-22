# Security

Please report a vulnerability through GitHub: open the Security tab of this repository and choose
"Report a vulnerability". Do not open a public issue for it.

Only the latest release is supported.

In scope: any way in which unhunk itself changes the user's checkout, index, refs, stash or
configuration; deletes something it did not create; runs a program from the repository that the user
did not ask for; or prints
control characters or Markdown from a change without escaping them.

Not in scope: what the code of the change does when its tests run. unhunk is not a sandbox, and
running tests means running that code.
