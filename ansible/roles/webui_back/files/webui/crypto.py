"""Chiffrement asymétrique (age) du mot de passe SSH d'une VM. Le back CHIFFRE avec la
clé PUBLIQUE (recipient) du runner ; seul le RUNNER déchiffre (il détient la clé privée)
au moment du provisioning. Conséquence : AUCUN mot de passe en clair dans tenants.yml
(fichier versionné dans git). Shell vers `age` (déjà installé sur le back).
"""
import os
import subprocess

PWD_AGE_RECIPIENT = os.environ.get("WEBUI_PWD_AGE_RECIPIENT", "")


class CryptoError(Exception):
    """Chiffrement indisponible ou échoué."""


def encrypt_password(plaintext):
    """Chiffre `plaintext` en age armuré ASCII vers le recipient du runner. Renvoie le
    ciphertext (str, multi-lignes). Lève CryptoError si le recipient manque ou age échoue."""
    if not PWD_AGE_RECIPIENT:
        raise CryptoError("chiffrement du mot de passe indisponible (recipient age absent)")
    r = subprocess.run(["age", "-a", "-r", PWD_AGE_RECIPIENT],
                       input=plaintext.encode(), capture_output=True)
    if r.returncode != 0:
        raise CryptoError(f"age: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode()
