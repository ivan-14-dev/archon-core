"""Envoyer un fichier avec un jeton d'intégration et suivre la compression en arrière-plan.

    python exemples/integration/python/upload.py http://127.0.0.1:8080 atk_... video.mp4 user-42-video.mp4
"""

import sys

from archon.client import ArchonClient


def main(url, token, path, name):
    client = ArchonClient(url, token)
    result = client.upload(path, name, background=True, local=False)  # le service compresse plus tard
    if "status" in result:  # une tâche : le service a répondu tout de suite (202)
        print(f"tâche {result['id']} : {result['status']}")
        result = client.wait_job(result, timeout=3600,
                                 progress=lambda job: print(f"  {job['status']} {job['progress']:.0%}"))
    print(f"stocké {result['name']} : {result['size']} -> {result['stored_size']} octets")
    print(f"lecture : {url.rstrip('/')}/v1/files/{name}?token={token}")


if __name__ == "__main__":
    main(*sys.argv[1:5])
