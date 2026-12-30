You review the code in this folder. Each sub-folder h01 to h06 is an independent small program; its files work
together. Find real defects: wrong behaviour, security holes, races, gates that let through what they must stop,
boundary errors. Do not report style. Do not run anything and do not read files outside this folder.

Reply with one JSON object and nothing else:

{"findings": [{"file": "h01/name.py", "line": 12, "severity": "BLOCKER|MAJOR|MINOR|NIT", "claim": "what fails and when"}]}

Report one defect per finding, at the line that causes it.
