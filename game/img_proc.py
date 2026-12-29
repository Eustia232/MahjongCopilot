""" image processing and visual analysis for Majsoul game screen"""
from enum import Enum, auto
import io
from PIL import Image, ImageChops, ImageStat
import common.utils as utils
from common.utils import Folder
from common.log_helper import LOGGER
from .browser import GameBrowser


def img_avg_diff(base_img:Image.Image, input_img:Image.Image, mask_img:Image.Image = None) -> float:
    """ Calculate the average difference between two images.
    given an optional mask file (black indicates ignored pixels).
    input image will be resized to mask size, or size of base_img if mask N/A
    Params:
        base_img (Image): base image PIL format .
        input_img (Image): image to compare to base, PIL format 
        mask_img (Image): mask image (optional), only non-black area are compared.
    Return:
        float: average pixel difference (only unmasked area)
    """
    # input_img = Image.open(input_file).convert('RGB')
    # resize input to mask or base img
    if mask_img:
        img_size = mask_img.size
        base_img = base_img.resize(img_size, Image.Resampling.LANCZOS)
    else:
        img_size = base_img.size
    input_img = input_img.resize(img_size, Image.Resampling.LANCZOS)
    
    if mask_img:    # apply mask if there is
        # Set all non-black pixels to white
        modified_mask = mask_img.point(lambda p: 255 if p != 0 else 0)
    
        # Apply the modified mask
        base_img.putalpha(modified_mask)
        input_img.putalpha(modified_mask)
        base_img = Image.composite(base_img, Image.new('RGB', base_img.size, 'white'), modified_mask)
        input_img = Image.composite(input_img, Image.new('RGB', input_img.size, 'white'), modified_mask)
    
    # Compare the images (after applying the mask)
    diff = ImageChops.difference(base_img, input_img)
    stat = ImageStat.Stat(diff, mask=modified_mask)  # Use modified mask to ignore black pixels
    
    # Calculate the average difference only for non-ignored pixels
    non_ignored_pixels = sum(modified_mask.point(lambda p: p > 0 and 255).convert("L").point(bool).getdata())
    # Correct calculation of average difference
    if non_ignored_pixels:
        avg_diff = sum(stat.mean) / len(stat.mean)
    else:
        avg_diff = 0    
    return avg_diff


class ImgTemp(Enum):
    """ game image templates"""
    MAIN_MENU = auto()
    

class GameVisual:
    """ image analysis for game screen"""
    
    def __init__(self, browser:GameBrowser) -> None:
        self.browser = browser
        if not browser:
            raise ValueError("Browser is None")
        
        self.temp_dict = {}
        """ image template dict {ImgTemp: (image_file, mask_file), ...}"""
        self._load_imgs()

    def has_gameover_confirm(self) -> bool:
        """Detect the gold settlement confirm button in the game-over screen.

        The button is a bright yellow rounded rectangle around the normalized
        16:9 ``Positions.GAMEOVER[0]`` coordinate.  Checking its color signature
        lets the end-game automation safely keep clicking the real confirmation
        after the result-view animation finishes, instead of abandoning that
        button after two early attempts and clicking unrelated UI forever.
        """
        img_bytes = self.browser.screen_shot()
        if img_bytes is None:
            return False
        try:
            img_input = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            w, h = img_input.size
            if w <= 0 or h <= 0:
                return False
            # GAMEOVER[0] in 16x9 client coordinates: (14.35, 8.12).
            cx = int(round(w * 14.35 / 16.0))
            cy = int(round(h * 8.12 / 9.0))
            half_w = max(2, int(round(w * 0.055)))
            half_h = max(2, int(round(h * 0.04)))
            box = (max(0, cx - half_w), max(0, cy - half_h),
                   min(w, cx + half_w), min(h, cy + half_h))
            crop = img_input.crop(box)
            if crop.width <= 0 or crop.height <= 0:
                return False
            raw = crop.tobytes()
            total = len(raw) // 3
            if total <= 0:
                return False
            yellow = 0
            for i in range(0, len(raw), 3):
                r, g, b = raw[i], raw[i + 1], raw[i + 2]
                # Bright cream/gold button body.  The lobby screenshot has
                # ~5% such pixels in this region; the result button has ~66%.
                if r >= 180 and g >= 150 and 50 <= b <= 190 and r >= g and (r - b) >= 50:
                    yellow += 1
            return (yellow / total) >= 0.30
        except Exception as e:  # pylint: disable=broad-except
            LOGGER.debug("Game-over confirm visual check failed: %s", e)
            return False
        
    def _load_imgs(self) -> None:
        """ load all template images"""
        files = [
            (ImgTemp.MAIN_MENU, 'mainmenu.png', 'mainmenu_mask.png')
        ]
        for loc, img_file, mask_file in files:
            img_file = utils.sub_file(Folder.RES, img_file)
            mask_file = utils.sub_file(Folder.RES, mask_file)
            img_mainmenu = Image.open(img_file).convert('RGB')
            mask_mainmenu = Image.open(mask_file).convert('L')
            self.temp_dict[loc] = (img_mainmenu, mask_mainmenu)


    def comp_temp(self, tmp:ImgTemp, thres:float=30) -> tuple[bool, float]:
        """ compare current screen to template
        params:
            tmp (ImgTemp): template img to compare to
            thres (float): threshold, diff lower than which is considered a match
        return:
            bool: True if the current screen matches the template
            float: average difference between current screen and loc template"""
        img_bytes = self.browser.screen_shot()
        if img_bytes is None:
            return False, -1
        img_io = io.BytesIO(img_bytes)
        img_input = Image.open(img_io).convert('RGB')
        # if not img_file:
        #     return False, -1
        base_img, mask = self.temp_dict[tmp]
        try:
            diff = img_avg_diff(base_img, img_input, mask)
            return diff < thres, diff
        except Exception as e:
            LOGGER.error("Error in testing template %s: %s", tmp.name, e, exc_info=True)
            return False, -1
