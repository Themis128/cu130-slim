import json, subprocess
out = subprocess.run(['docker','ps','-aq'], capture_output=True, text=True).stdout.split()
rows = []
for cid in out:
    try:
        d = json.loads(subprocess.run(['docker','inspect',cid], capture_output=True, text=True).stdout)[0]
    except Exception:
        continue
    name = d['Name'].lstrip('/')
    state = d['State']['Status']
    for m in d.get('Mounts') or []:
        src = m.get('Source','')
        if '/home/tbaltzakis' in src or src.startswith('/wsl/') or 'Ubuntu' in src:
            rows.append(f"{name}|{state}|{m.get('Type')}|{src}|{m.get('Destination')}")
print('\n'.join(sorted(set(rows))))
