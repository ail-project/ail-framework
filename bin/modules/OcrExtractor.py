#!/usr/bin/env python3
# -*-coding:UTF-8 -*
"""
The OcrExtractor Module
======================

"""

##################################
# Import External packages
##################################
import os
import sys

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from modules.abstract_module import AbstractModule
from lib.ConfigLoader import ConfigLoader
from lib.objects import Ocrs


class OcrExtractor(AbstractModule):
    """
    OcrExtractor for AIL framework
    """

    def __init__(self):
        super(OcrExtractor, self).__init__()

        # Waiting time in seconds between to message processed
        self.pending_seconds = 1

        config_loader = ConfigLoader()
        self.r_cache = config_loader.get_redis_conn("Redis_Cache")

        # Send module state to logs
        self.logger.info(f'Module {self.module_name} initialized')

    def is_cached(self):
        return self.r_cache.exists(f'ocr:no:{self.obj.id}')

    def add_to_cache(self):
        self.r_cache.setex(f'ocr:no:{self.obj.id}', 86400, 0)

    def compute(self, message):
        image = self.get_obj()
        if self.is_cached():
            return
        if image.is_gif():
            self.logger.warning(f'Ignoring GIF: {image.id}')
            return

        ocr = Ocrs.Ocr(image.id)
        if ocr.exists():
            ocr.update_correlation(date=message)
            return

        try:
            texts = Ocrs.extract_text(image.get_filepath())
        except Ocrs.InvalidOcrImage as error:
            self.logger.warning(error)
            if self.queue.submission_id:
                raise
            image.add_tag('infoleak:confirmed="false-positive"')
            texts = None

        ocr = Ocrs.create(image.id, texts) if texts else None
        if ocr:
            print(ocr.get_global_id())
            self.add_message_to_queue(ocr)
        else:
            self.add_to_cache()


if __name__ == '__main__':

    module = OcrExtractor()
    module.run()
