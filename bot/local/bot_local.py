""" Bot Mortal Local """

from pathlib import Path
import threading

from common.settings import model_category
from common.utils import LocalModelException
from common.log_helper import LOGGER
from bot.local.engine import get_engine
from bot.bot import BotMjai, GameMode


class BotMortalLocal(BotMjai):
    """ Mortal model based mjai bot"""
    def __init__(self, model_files:dict[GameMode, str]) -> None:
        """ params:
        model_files(dicty): model files for different modes {mode, file_path}
        """
        super().__init__("Local Mortal Bot")   
        self._supported_modes: list[GameMode] = []  
        self.model_files = model_files
        self._engines:dict[GameMode, any] = {}
        problems = []
        for mode, filename in model_files.items():
            category = "3p" if mode == GameMode.MJ3P else "4p"
            if not Path(filename).is_file():
                problem = f"Missing {category} policy weight: {filename}"
            elif (actual := model_category(filename)) != category:
                raise LocalModelException(f"Expected {category} policy, selected {actual} model: {filename}")
            else:
                try:
                    loader = get_engine
                    if mode == GameMode.MJ3P:
                        from bot.local.engine3p import get_engine as loader
                    self._engines[mode] = loader(filename)
                    continue
                except Exception as exc:
                    problem = f"Cannot load {category} policy: {exc}"
            LOGGER.warning("%s", problem)
            problems.append(problem)
        self._supported_modes = list(self._engines)
        if not self._supported_modes:
            raise LocalModelException("; ".join(problems) or "No policy weight configured")

        self.mjai_bot = None
        self.ignore_next_turn_self_reach:bool = False
        # thread lock for mjai.bot access
        # "mutable borrow" issue when running multiple methods at the same time        
        self.lock = threading.Lock()
    
    @property 
    def supported_modes(self) -> list[GameMode]:
        return self._supported_modes
    
    
    def _get_engine(self, mode: GameMode):
        return self._engines.get(mode, None)
    