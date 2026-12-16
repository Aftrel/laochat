# Encrypted snapshot

The four numbered parts form a single age file. Each authorized identity can decrypt it independently. Keep private keys and the decrypted output outside this checkout. A recipient can read the whole snapshot.

Use Python 3.12 and pyrage 1.4.0. Verify the trusted ciphertext digest independently before decryption. The helper reads the key from a local file, checks all hashes and SQLite databases, then extracts to a new directory. It does not start the bot or overwrite a running instance.

~~~sh
python -m pip install pyrage==1.4.0
python restore_snapshot.py /path/to/identity.agekey /path/to/new-private-directory
~~~

For the original Windows layout, current/bot holds the program. The other directories under current are relative to LOCALAPPDATA. Keep the previous version and reference documents separate. Stop any existing instance and back up its files before switching versions. Log in again on the destination.
