#!/usr/bin/env python3
import os
import sys

sys.path.append(os.environ['AIL_HOME'])
##################################
# Import Project packages
##################################
from update.bin.ail_updater import AIL_Updater


class Updater(AIL_Updater):
    def update(self):
        # Older releases could leave a hunt in several state sets, even after deletion.
        db = self.config.get_db_conn('Kvrocks_Trackers')
        states = ('pending', 'running', 'paused', 'completed')
        members = {state: db.smembers(f'retro_hunts:{state}') for state in states}
        task_ids = db.smembers('retro_hunts:all').union(*members.values())
        for task_uuid in task_ids:
            current = db.hget(f'retro_hunt:{task_uuid}', 'state')
            with db.pipeline() as pipe:
                for state, ids in members.items():
                    if state != current and task_uuid in ids:
                        pipe.srem(f'retro_hunts:{state}', task_uuid)
                    elif state == current and task_uuid not in ids:
                        pipe.sadd(f'retro_hunts:{state}', task_uuid)
                pipe.execute()


if __name__ == '__main__':
    Updater('v7.3').run_update()
