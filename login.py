"""Interactive first-time Pyrogram authorization, separate from the streamer."""
import argparse
import os

import radio_lib as lib
import rtmp_radio as rtmp
from pathlib import Path
from pyrogram import Client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--station', choices=lib.STATIONS, default='mix')
    args = parser.parse_args()
    os.umask(0o077)
    with lib.use_station(args.station):
        cfg = rtmp.load_config()
        directory = Path(cfg['session_dir'])
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        api_id, api_hash = rtmp.resolve_api(cfg)
        with Client(cfg['session_name'], workdir=str(directory), api_id=api_id,
                    api_hash=api_hash, no_updates=True) as app:
            app.get_me()
            print('Telegram session authorized.')


if __name__ == '__main__':
    main()
