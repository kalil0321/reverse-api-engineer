

**Permission and limits:** end `{scripts_dir}/README.md` with a section of that name. You write it yourself, filled in, so that whoever runs the client knows how to use it fairly. One short line each, from what you saw and from what the client's code really does, never a promise its code does not keep:
- **Permission**: what the client reads and how: pages open to everyone, the user's own account, or an official API with the address of its documentation. Whether the user owns the site or has its written permission is theirs to say: state it when the mission says so, else write "to confirm before you run it"
- **Terms and robots.txt**: what robots.txt says of the paths the client calls and any delay it asks for, with the date you read it, and the address of the site's terms if you came across one, without what makes it personal. Say what you did not read. Never write that the terms allow this use: the user has to read them
- **Pace**: the delay between two requests and the most requests or pages one run makes, as the code sets them, and where to change them. Say so when it has no limit
- **When it stops**: what it does on a 401, a 403 and a 429, and whether it waits as long as `Retry-After` asks
- **How it presents itself**: the User-Agent it sends, as it is, also when it is a browser's. When it names a person or a company, say only that it does, and which variable of `.env` holds it if there is one
- **What it changes**: the calls that write something on the site and what guards them, or "it only reads"
- **Personal data**: the kinds of data about people it returns, such as names or emails, or "none". How long to keep them is the user's choice: say that it is to be decided

This section holds no value from `.env` or from the user's account, and no name, email or other detail of the user, their company or anyone seen on the site, in an address either: say only what kind of data it is. When a later change to the client makes a line untrue, correct it.
