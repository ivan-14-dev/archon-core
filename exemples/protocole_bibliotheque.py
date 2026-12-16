"""ARCHON comme protocole dans du code Python, sans serveur.

Exécution : python exemples/protocole_bibliotheque.py
"""

import os
import socket
import tempfile
import threading

import archon


def envoyer_compresse(connexion, donnees, taille_morceau=64 * 1024):
    """Émetteur : compresse au fil de l'eau ; seuls des blocs complets partent."""
    compresseur = archon.Compressor("fast", block_size=256 * 1024)
    for debut in range(0, len(donnees), taille_morceau):
        connexion.sendall(compresseur.compress(donnees[debut:debut + taille_morceau]))
    connexion.sendall(compresseur.flush())
    connexion.shutdown(socket.SHUT_WR)
    print(f"émis   : {compresseur.input_bytes:,} octets -> {compresseur.output_bytes:,} "
          f"({compresseur.blocks} blocs)")


def recevoir_decompresse(connexion):
    """Récepteur : chaque bloc rendu est déjà vérifié ; flush() valide l'archive entière."""
    decompresseur = archon.Decompressor(limits=archon.ResourceLimits(max_output_bytes=1 << 30))
    morceaux = []
    while paquet := connexion.recv(16 * 1024):
        morceaux.extend(decompresseur.iter_decompress(paquet))
    decompresseur.flush()  # ValueError si l'archive est tronquée ou corrompue
    print(f"reçu   : {decompresseur.input_bytes:,} octets -> {decompresseur.output_bytes:,}, "
          f"empreinte {decompresseur.summary['checksum'].hex()[:16]}…")
    return b"".join(morceaux)


def transport_socket():
    donnees = b"".join(b"mesure %08d;temperature=21.5;humidite=40\n" % i for i in range(100_000))
    emetteur, recepteur = socket.socketpair()
    with emetteur, recepteur:
        fil = threading.Thread(target=envoyer_compresse, args=(emetteur, donnees))
        fil.start()
        recu = recevoir_decompresse(recepteur)
        fil.join()
    assert recu == donnees


def fichiers_comme_gzip(dossier):
    chemin = os.path.join(dossier, "journal.txt.archon")
    with archon.open(chemin, "wt", compression="balanced") as journal:  # publication atomique
        for i in range(1000):
            journal.write(f"ligne {i}\n")
    with archon.open(chemin, "rt") as journal:
        lignes = journal.readlines()
    print(f"fichier: {len(lignes)} lignes relues depuis {os.path.getsize(chemin):,} octets")

    archive = archon.compress(b"donnees" * 1000, "ultra")
    assert archon.decompress(archive) == b"donnees" * 1000
    print(f"mémoire: 7 000 octets -> {len(archive)} octets ({archon.MEDIA_TYPE})")

    source = os.path.join(dossier, "source.bin")
    with open(source, "wb") as f:
        f.write(os.urandom(1000) * 3000)
    resultat = archon.compress_file(source, source + ".archon", workers=2)
    taille = archon.decompress_file(source + ".archon", os.path.join(dossier, "copie.bin"), workers=2)
    print(f"fichier: {taille:,} octets restaurés, ratio {resultat.compression_ratio:.3f}")


if __name__ == "__main__":
    transport_socket()
    with tempfile.TemporaryDirectory() as dossier:
        fichiers_comme_gzip(dossier)
