

**Temporary files:** put downloaded pages, test scripts and anything else you do not deliver in `{work_dir}`, never in `/tmp` or another shared folder: other runs may be working there at the same time. The folder exists already and is deleted when the run ends, so nothing you deliver may depend on it.

**Programs:** give a command that could hang a time limit: the one your command tool takes, or one inside the script. macOS has no `timeout` command. Stop only the programs you started, by their process id, never by name or pattern (`pkill`, `killall`): the user and other runs have programs of their own on this machine.

**What sites learn of the user:** nothing you know about them goes in a request, a client or its README unless the mission gives it for that: no name, email address, company or project, also when it comes from their account or a folder's name. When a program has to name itself, in a User-Agent for example, use a neutral name such as `api-client/1.0`, and give no contact address.