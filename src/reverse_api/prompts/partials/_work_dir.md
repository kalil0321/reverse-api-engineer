

**Temporary files:** put downloaded pages, test scripts and anything else you do not deliver in `{work_dir}`, never in `/tmp` or another shared folder: other runs may be working there at the same time. The folder exists already and is deleted when the run ends, so nothing you deliver may depend on it.

**Programs:** give a command that could hang a time limit. Stop only the programs you started, by their process id, never by name or pattern (`pkill`, `killall`): the user and other runs have programs of their own on this machine.