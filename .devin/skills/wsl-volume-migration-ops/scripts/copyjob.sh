#!/bin/bash
# In-VM copy: distro-resident state -> named volumes. Runs inside ONE helper container.
# Launch pattern:
#   docker run -d --name migcopy \
#     -v /home/tbaltzakis/cu130-slim:/real:ro \
#     -v /home/tbaltzakis/cu130-slim-deploy:/src:ro \
#     -v /home/tbaltzakis/copyjob.sh:/job.sh:ro \
#     -v comfyui-models:/dst-models [... one -v per volume ...] \
#     alpine sh /job.sh
# NOTE: /real is the REAL checkout — deploy-tree storage-* entries are symlinks
# into it, and containers cannot traverse symlinks that escape the mount root.
R=/real
D=/src
echo "copy-start $(date +%s)"
cp -a $R/storage-models/models/. /dst-models/ 2>&1 | head -2; echo models-done $(date +%s)
cp -a $R/storage-user/user/. /dst-user/ 2>/dev/null; echo user-done
cp -a $R/storage-user/input/. /dst-input/ 2>/dev/null; echo input-done
cp -a $R/storage-user/output/. /dst-output/ 2>/dev/null; echo output-done
cp -a $R/storage-user/metadata/. /dst-metadata/ 2>/dev/null; echo metadata-done
cp -a $R/storage-user/custom_nodes/. /dst-custom-nodes/ 2>/dev/null; echo custom-nodes-done
cp -a $R/comfyui/profiles/. /dst-profiles/ 2>/dev/null; echo slim-profiles-done
cp -a $D/comfyui/profiles/. /dst-profiles/ 2>/dev/null; echo deploy-profiles-done
cp -a $D/n8n-data/. /dst-n8n/ 2>/dev/null; echo n8n-done
cp -a $D/comfyui-workflows/. /dst-workflows/ 2>/dev/null; echo workflows-done
cp -a $D/notebooks/. /dst-notebooks/ 2>/dev/null; echo notebooks-done
echo "copy-all-done $(date +%s)"
# POST-VERIFY (mandatory — never trust the exit codes alone):
#   docker run --rm -v comfyui-models:/m alpine sh -c "du -sh /m; ls /m | wc -l"
