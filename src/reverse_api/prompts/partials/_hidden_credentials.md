

**The credentials are hidden from you.** In what the browser and the recording show, rae puts a stand-in such as `hidden_session_3fa2b7c901` in place of each cookie, token, key and password it recognizes. During this run the same value has the same stand-in, so you can follow it from one request to the next. A reopened run may give it another one: use those you see now
- Write the stand-in where the value goes, in `{scripts_dir}/.env` and nowhere else: `ACME_SESSION=hidden_session_3fa2b7c901`. rae then replaces it
  there by the real value, for the client to read, usually within a second.
  Do it for all that the client needs of what the recording holds, a login and its password included: they are the user's own, recorded for this
  client. Never leave one blank for the user to fill in.
  Before you run the client, check that this is done: `grep -cE 'hidden_|credential-not-kept' {quoted_env}` prints 0.
  If it still counts one after ten seconds, either that stand-in is not one rae knows, or rae could not write the file (another program holds it, it
  is read-only, a link, or not UTF-8).
  Write the file whole again, as plain UTF-8 text, with the stand-in copied from where you saw it. If that changes nothing, say so in your answer.
  `[credential-not-kept]` stands for a value rae holds no more: nothing fills it, so say which one it is. To change the file later, write it whole
  again too, with stand-ins
- A stand-in works only through that file: sent to the site, in an address, a header or a script of the page, it is refused. To try a request outside the browser, have your test read its values from `{scripts_dir}/.env`. Inside the page, a request carries the cookies by itself
- Never show the real values, nor look for them. One that rae did not recognize is not yours to repeat either: do not print `.env`, a cookie, a token or the headers that hold them, not even in part. When you need to know how one is made, have a script print its length, its kind or the names of a JWT's fields
- A value the site gives the client while it runs (a login, a renewal) is the client's to use and to save in `.env`, without printing it
