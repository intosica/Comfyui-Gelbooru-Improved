import os
import json
from PIL import Image, ImageOps
import re
import requests
import base64
import io
import numpy as np
import torch
import boto3
import comfy
import time
import urllib.parse
import random
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from PIL import ImageDraw, ImageFont


def not_available_image():
    img = Image.new("RGB", (512, 512), color=(30, 30, 30))
    try:
        draw = ImageDraw.Draw(img)
        text = "gelbooru not available"
        try:
            font = ImageFont.truetype("arial.ttf", 36)
        except Exception:
            font = ImageFont.load_default()
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text(((512 - tw) // 2, (512 - th) // 2), text, fill=(200, 200, 200), font=font)
    except Exception:
        pass
    return img


def _refresh_file_url(post_id, api_credentials, site="Gelbooru"):
    if not post_id:
        return ""
    parsed = urllib.parse.parse_qs(api_credentials.lstrip('&'))
    api_key = parsed.get('api_key', [''])[0]
    user_id = parsed.get('user_id', [''])[0]
    base = "https://gelbooru.com/index.php" if site == "Gelbooru" else "https://api.rule34.xxx/index.php"
    url = f"{base}?page=dapi&s=post&q=index&id={post_id}&json=1"
    if api_key and user_id:
        url += f"&api_key={api_key}&user_id={user_id}"
    try:
        r = requests.get(url, timeout=10, verify=True)
        posts = r.json().get('post', []) if site == "Gelbooru" else r.json()
        if posts:
            return posts[0].get("file_url", "")
    except Exception:
        pass
    return ""


COLORED_BG = ['black_background', 'aqua_background', 'white_background', 'colored_background', 'gray_background', 'blue_background', 'green_background', 'red_background', 'brown_background', 'purple_background', 'yellow_background', 'orange_background', 'pink_background', 'plain', 'transparent_background', 'simple_background', 'two-tone_background', 'grey_background']
ADD_BG = ['outdoors', 'indoors']
BW_BG = ['monochrome', 'greyscale', 'grayscale']


TAG_TYPES_PATH = os.path.join(os.path.dirname(__file__), 'tag_types.json')
TAG_TYPE_IDS = {"artist": 1, "character": 4}
tag_types = json.load(open(TAG_TYPES_PATH)) if os.path.exists(TAG_TYPES_PATH) else {}


def fetch_tag_types(site, tags, api_credentials):
    # Post JSON has no tag categories, so look them up (type 1 = artist, 4 = character) and cache on disk.
    known = tag_types.setdefault(site, {})
    missing = [t for t in dict.fromkeys(tags) if t not in known]
    if missing:
        base = "https://gelbooru.com/index.php" if site == "Gelbooru" else "https://api.rule34.xxx/index.php"
        url = f"{base}?page=dapi&s=tag&q=index&json=1&{api_credentials.lstrip('&')}"
        try:
            if site == "Gelbooru":
                for i in range(0, len(missing), 100):
                    r = requests.get(f"{url}&names={urllib.parse.quote(' '.join(missing[i:i + 100]))}", timeout=15)
                    known.update({t["name"]: t["type"] for t in r.json().get("tag", [])})
            else:
                # rule34 only resolves one name per request
                def one(t):
                    return ET.fromstring(requests.get(f"{url}&name={urllib.parse.quote(t)}", timeout=15).content)
                with ThreadPoolExecutor(8) as pool:
                    for root in pool.map(one, missing):
                        known.update({t.get("name"): int(t.get("type")) for t in root})
            with open(TAG_TYPES_PATH, 'w') as f:
                json.dump(tag_types, f)
        except (requests.RequestException, ValueError, ET.ParseError) as e:
            print(f"[WARN] {site} tag type lookup failed, tags left unfiltered: {e}")
    return known


def load_bad_tags():
    path = os.path.join(os.path.dirname(__file__), 'bad_tags.txt')
    if os.path.exists(path):
        with open(path, 'r') as f:
            return [t.strip() for t in f.read().split(',') if t.strip()]
    return []

def load_good_tags():
    path = os.path.join(os.path.dirname(__file__), 'good_tags.txt')
    if os.path.exists(path):
        with open(path, 'r') as f:
            return [t.strip() for t in f.read().split(',') if t.strip()]
    return []


def loadImageFromUrl(url, max_width=0, max_height=0):
    if url.startswith("data:image/"):
        i = Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))
    elif url.startswith("s3://"):
        s3 = boto3.client('s3')
        bucket, key = url.split("s3://")[1].split("/", 1)
        obj = s3.get_object(Bucket=bucket, Key=key)
        i = Image.open(io.BytesIO(obj['Body'].read()))
    else:
        time.sleep(0.1)
        headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://gelbooru.com/"}
        response = requests.get(url, timeout=10, headers=headers)
        if response.status_code != 200:
            raise Exception(f"Failed to fetch {url}: HTTP {response.status_code}")

        content_type = response.headers.get("content-type", "")
        if "image" not in content_type:
            time.sleep(1.0)
            response = requests.get(url, timeout=10, headers=headers)
            content_type = response.headers.get("content-type", "")
            if response.status_code != 200 or "image" not in content_type:
                raise Exception(
                    f"URL did not return an image (status={response.status_code}, "
                    f"content-type={content_type or 'unknown'}): {url}"
                )

        try:
            i = Image.open(io.BytesIO(response.content))
        except Exception as e:
            raise Exception(f"Could not decode image from {url}: {e}")

    i = ImageOps.exif_transpose(i)

    # Enforce size limits: error out if the image exceeds either limit
    if max_width > 0 and i.width > max_width:
        raise Exception(f"Image width {i.width} exceeds max_width limit of {max_width}: {url}")
    if max_height > 0 and i.height > max_height:
        raise Exception(f"Image height {i.height} exceeds max_height limit of {max_height}: {url}")

    if i.mode != "RGBA":
        i = i.convert("RGBA")

    alpha = i.split()[-1]
    image = Image.new("RGB", i.size, (0, 0, 0))
    image.paste(i, mask=alpha)

    image = np.array(image).astype(np.float32) / 255.0
    image = torch.from_numpy(image)[None,]
    if "A" in i.getbands():
        mask = np.array(i.getchannel("A")).astype(np.float32) / 255.0
        mask = 1.0 - torch.from_numpy(mask)
    else:
        mask = torch.zeros((64, 64), dtype=torch.float32, device="cpu")

    return (image, mask)

def pil2tensor(image):
    return torch.from_numpy(np.array(image).astype(np.float32) / 255.0).unsqueeze(0)

class UrlsToImage:
    @classmethod
    def INPUT_TYPES(s):
        return {"required": {
            "urls": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False, "tooltip": "Image URLs to load, one per line (supports http://, data:image/, s3://)"}),
            "max_width": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum width (0 = no limit)"}),
            "max_height": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum height (0 = no limit)"})
        }}
    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES=("images",)
    OUTPUT_TOOLTIPS = ("Loaded image tensor(s) from the provided URLs",)
    FUNCTION = "execute"
    CATEGORY = "Gelbooru"

    def execute(self, urls, max_width=0, max_height=0):
        url_list = [u.strip() for u in urls.split("\n") if u.strip()]
        if not url_list:
            raise Exception("UrlsToImage: no URLs provided")
        print(url_list)
        images = []
        for u in url_list:
            try:
                img, _ = loadImageFromUrl(u, max_width, max_height)
                images.append(img)
            except Exception as e:
                print(f"[WARN] Skipping {u}: {e}")
        if not images:
            raise Exception("UrlsToImage: no images loaded (all URLs were skipped or failed)")
        firstImage = images[0]
        restImages = images[1:]
        if len(restImages) == 0:
            return (firstImage,)
        else:
            image1 = firstImage
            for image2 in restImages:
                if image1.shape[1:] != image2.shape[1:]:
                    image2 = comfy.utils.common_upscale(image2.movedim(-1, 1), image1.shape[2], image1.shape[1], "bilinear", "center").movedim(1, -1)
                image1 = torch.cat((image1, image2), dim=0)
            return (image1,)


class GelbooruRandom:
    _CACHE_KEY = "GelbooruRandom"
    _CACHE_VERSION = 3

    def __init__(self):
        self.last_prompt = ""
        self.previous_prompt = ""
        self.file_url = ""
        self.previous_file_url = ""
        self.post_id = ""
        self.previous_post_id = ""
        self.image = None
        self._load_cache()

    def _cache_path(self):
        return os.path.join(os.path.dirname(__file__), "gelbooru_prompt_cache.json")

    def _load_cache(self):
        path = self._cache_path()
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    data = json.load(f)
                cached = data.get(self._CACHE_KEY)
                if cached and cached.get('version') == self._CACHE_VERSION:
                    self.last_prompt = tuple(cached['last_prompt'])
                    self.file_url = cached['file_url']
                    self.previous_prompt = tuple(cached.get('previous_prompt', [])) if cached.get('previous_prompt') else ""
                    self.previous_file_url = cached.get('previous_file_url', "")
            except Exception:
                self.last_prompt = ""
                self.previous_prompt = ""
                self.file_url = ""
                self.previous_file_url = ""

    def _save_cache(self):
        if not self.last_prompt:
            return
        path = self._cache_path()
        try:
            data = {}
            if os.path.exists(path):
                with open(path, 'r') as f:
                    data = json.load(f)
            data[self._CACHE_KEY] = {
                'version': self._CACHE_VERSION,
                'last_prompt': list(self.last_prompt),
                'previous_prompt': list(self.previous_prompt) if self.previous_prompt else [],
                'file_url': self.file_url,
                'previous_file_url': self.previous_file_url,
            }
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "use_custom_prompt": ("BOOLEAN", {"default": False, "tooltip": "Enable custom prompt override - replaces imgtags entirely with custom_prompt input"}),
                "site":(["Gelbooru", "Rule34"],{"tooltip": "Image board to search: Gelbooru or Rule34"}),
                "OR_tags": ("STRING", {"default": "", "multiline": True, "tooltip": "At least one of these tags must be present (broadens results). Example: blonde, red_hair finds images with EITHER blonde OR red_hair. Use when you want variants (hair colors, poses, outfits) in one search"}),
                "AND_tags": ("STRING", {"default": "", "multiline": True, "tooltip": "All of these tags must be present on the image (narrows results). Example: 1girl, smile finds images with BOTH 1girl AND smile"}),
                "exclude_tag": ("STRING", {"default": "animated,", "multiline": True, "tooltip": "Tags to exclude from results (comma-separated)"}),
                "remove_tags": ("STRING", {"default": "censored, mosaic_censoring, bar_censor", "multiline": True, "tooltip": "Tags to remove from the output imgtags (comma-separated). Useful for filtering out unwanted tags from the result"}),
                "add_good_tags": ("BOOLEAN", {"default": True, "tooltip": "Prepend quality tags (masterpiece, best quality, etc.) from good_tags.txt"}),
                "remove_bad_tags": ("BOOLEAN", {"default": True, "tooltip": "Remove known bad tags (watermark, text, censored, etc.) loaded from bad_tags.txt"}),
                "convert_underscore": ("BOOLEAN", {"default": False, "tooltip": "Convert underscores to spaces in tags"}),
                "change_background": (["Don't Change", "Add Background", "Remove Background", "Remove All"], {"default": "Don't Change", "tooltip": "Add or remove background-related tags from the result"}),
                "change_color": (["Don't Change", "Colored", "Limited Palette", "Monochrome"], {"default": "Don't Change", "tooltip": "Add or remove color-related tags from the result"}),
                "Safe": ("BOOLEAN", {"default": True, "tooltip": "Include Safe/General rated posts"}),
                "Questionable": ("BOOLEAN", {"default": True, "tooltip": "Include Questionable/Sensitive rated posts"}),
                "Explicit": ("BOOLEAN", {"default": True, "tooltip": "Include Explicit rated posts"}),
                "score": ("INT", {"default": 0, "min": 0, "max": 0xffffffffffffffff, "tooltip": "Minimum score threshold (0 = no filter)"}),
                "gelbooru_api": ("STRING", {"default": "", "tooltip": "Gelbooru credentials, used when site = Gelbooru. Format: api_key=YOUR_KEY&user_id=YOUR_ID (bottom of https://gelbooru.com/index.php?page=account&s=options)"}),
                "rule34_api": ("STRING", {"default": "", "tooltip": "Rule34 credentials, used when site = Rule34. Format: api_key=YOUR_KEY&user_id=YOUR_ID (https://rule34.xxx/index.php?page=account&s=options)"}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xffffffffffffffff}),
                "count": ("INT", {"default": 1, "min": 1, "max": 100, "tooltip": "Number of posts to fetch per request (max 100)"}),
                "max_width": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum width to limit received image to (0 = no limit)"}),
                "max_height": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum height to limit received image to (0 = no limit)"}),
                "use_last_prompt": (["Disabled", "Last Prompt", "Previous Prompt"], {"default": "Disabled", "tooltip": "Disabled: fetch new results. Last Prompt: reuse previous API response. Previous Prompt: reuse the response before last."}),
                "return_picture": ("BOOLEAN", {"default": False, "tooltip": "Download the first post's image and output as IMAGE tensor"}),
                "remove_character_tags": ("BOOLEAN", {"default": False, "tooltip": "Strip character tags (e.g. hatsune_miku) from imgtags. Works for Gelbooru and Rule34"}),
                "remove_artist_tags": ("BOOLEAN", {"default": False, "tooltip": "Strip artist tags from imgtags. Works for Gelbooru and Rule34"}),
            },
            "optional": {
                "extra_text": ("STRING", {"forceInput": True, "multiline": True, "tooltip": "Generated text from another node, prepended before the final output (connect only, not editable)"}),
                "custom_prompt": ("STRING", {"forceInput": True, "multiline": True, "tooltip": "Completely replaces imgtags output when use_custom_prompt is enabled (connect only)"}),
            },
        }
        
    RETURN_TYPES = ("STRING","STRING","STRING", "INT", "INT", "STRING","STRING","IMAGE")
    RETURN_NAMES = ("imgtags","imgurl","imgid","width", "height", "source", "url","IMAGE")
    OUTPUT_TOOLTIPS = (
        "All tags of the fetched post(s), comma-separated",
        "Direct file URL(s) of the image(s)",
        "Post ID(s) on the image board",
        "Width of the image(s) in pixels",
        "Height of the image(s) in pixels",
        "Source website URL(s) of the post(s)",
        "The full API query URL used for the request",
        "Image tensor (only populated when return_picture is enabled)",
    )
    FUNCTION = "get_value"
    CATEGORY = "Gelbooru"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        if kwargs.get('use_last_prompt', 'Disabled') != "Disabled":
            return False
        return time.time()

    def get_value(self, use_custom_prompt=False, site="Gelbooru", OR_tags="", AND_tags="", exclude_tag="", remove_tags="", add_good_tags=True, remove_bad_tags=True, convert_underscore=False, change_background="Don't Change", change_color="Don't Change", Safe=True, Questionable=True, Explicit=True, score=0, gelbooru_api="", rule34_api="", seed=0, count=1, max_width=0, max_height=0, use_last_prompt="Disabled", return_picture=False, remove_character_tags=False, remove_artist_tags=False, extra_text=None, custom_prompt=None):
        api_credentials = (rule34_api if site == "Rule34" else gelbooru_api).strip()
        cached = False
        img_url = ""
        if use_last_prompt == "Last Prompt" and self.last_prompt != "":
            cached = True
            imgtags, imgurl, imgid, width, height, source, url = self.last_prompt
            img_url = self.file_url
            if not self.post_id:
                self.post_id = imgid.split('\n')[0] if imgid else ""
        elif use_last_prompt == "Previous Prompt" and self.previous_prompt != "":
            cached = True
            imgtags, imgurl, imgid, width, height, source, url = self.previous_prompt
            img_url = self.previous_file_url
            if not self.previous_post_id:
                self.previous_post_id = imgid.split('\n')[0] if imgid else ""
            self.post_id = self.previous_post_id

        if not cached:
            parsed = urllib.parse.parse_qs(api_credentials.lstrip('&'))
            api_key = parsed.get('api_key', [''])[0]
            user_id = parsed.get('user_id', [''])[0]
            if not api_key and not user_id:
                raise ValueError(
                    f"{site} API credentials are required ({'rule34_api' if site == 'Rule34' else 'gelbooru_api'}).\n"
                    "Get your API key at the bottom of:\n"
                    + ("https://rule34.xxx/index.php?page=account&s=options" if site == "Rule34" else "https://gelbooru.com/index.php?page=account&s=options")
                )
            
            AND_tags = AND_tags.rstrip(',').rstrip(' ')
            AND_tags = AND_tags.split(',')
            AND_tags = [item.strip().replace(' ', '_').replace('\\', '') for item in AND_tags]
            AND_tags = [item for item in AND_tags if item]
            if len(AND_tags) > 1:
                AND_tags = '+'.join(AND_tags)
            else:
                AND_tags = AND_tags[0] if AND_tags else ''
            
            OR_tags = OR_tags.rstrip(',').rstrip(' ')
            OR_tags = OR_tags.split(',')
            OR_tags = [item.strip().replace(' ', '_').replace('\\', '') for item in OR_tags]
            OR_tags = [item for item in OR_tags if item]
            if len(OR_tags) > 1:
                 if site == "Rule34":
                    OR_tags = '( ' + ' ~ '.join(OR_tags) + ' )'
                 else:
                    OR_tags = '{' + ' ~ '.join(OR_tags) + '}'
            else:
                OR_tags = OR_tags[0] if OR_tags else ''

            exclude_tag = '+'.join('-' + item.strip().replace(' ', '_') for item in exclude_tag.split(','))
            
            score, count = str(score), str(count)

            rate_exclusion = ""
            
            if not Safe: 
                if site == "Rule34":
                    rate_exclusion += "+-rating%3asafe"
                elif site == "Gelbooru":
                    rate_exclusion += "+-rating%3ageneral"

            if not Questionable: 
                if site == "Rule34":
                    rate_exclusion += "+-rating%3aquestionable" 
                elif site == "Gelbooru":
                    rate_exclusion += "+-rating%3aquestionable+-rating%3aSensitive"

            if not Explicit: 
                if site == "Rule34":
                    rate_exclusion += "+-rating%3aexplicit" 
                elif site == "Gelbooru":
                    rate_exclusion += "+-rating%3aexplicit" 

            
            if site == "Rule34":
                base_url = "https://api.rule34.xxx/index.php"
            else:
                base_url = "https://gelbooru.com/index.php"
          
            query_params = (
                f"page=dapi&s=post&q=index&tags=sort%3arandom+"
                f"{exclude_tag}+{OR_tags}+{AND_tags}+{rate_exclusion}"
                f"+score%3a>{score}&api_key={api_key}&user_id={user_id}&limit={count}&json=1"
            )
            url = f"{base_url}?{query_params}".replace("-+", "")
            url = re.sub(r"\++", "+", url)
            
            time.sleep(0.1)
            response = requests.get(url, verify=True)

            if site == "Rule34":
                posts = response.json()
            else:
                posts = response.json().get('post', [])

            # Skip posts that exceed the size limit using the API's own width/height
            # metadata, so oversized images never reach the output URLs at all.
            if max_width > 0 or max_height > 0:
                filtered_posts = []
                for post in posts:
                    pw = int(post.get("width", 0) or 0)
                    ph = int(post.get("height", 0) or 0)
                    if max_width > 0 and pw > max_width:
                        print(f"[INFO] Skipping post {post.get('id')}: width {pw} exceeds max_width {max_width}")
                        continue
                    if max_height > 0 and ph > max_height:
                        print(f"[INFO] Skipping post {post.get('id')}: height {ph} exceeds max_height {max_height}")
                        continue
                    filtered_posts.append(post)
                posts = filtered_posts

            imgtags = '\n'.join(post.get("tags", "").replace(" ", ", ") for post in posts)
            imgurl = '\n'.join(post.get("file_url", "") for post in posts)
            imgid = '\n'.join(str(post.get("id", "")) for post in posts)
            width = '\n'.join(str(post.get("width", 0)) for post in posts)
            height = '\n'.join(str(post.get("height", 0)) for post in posts)
            source = '\n'.join(post.get("source", "") for post in posts)

            
            if self.last_prompt:
                self.previous_prompt = self.last_prompt
                self.previous_file_url = self.file_url
                self.previous_post_id = self.post_id
            self.last_prompt = (imgtags, imgurl, imgid, width, height, source, url)
            self.file_url = imgurl.split('\n')[0] if imgurl else ""
            self.post_id = imgid.split('\n')[0] if imgid else ""
            self._save_cache()

        if use_custom_prompt and custom_prompt is not None:
            imgtags = custom_prompt
            
        else:
            if remove_tags.strip():
                to_remove = set(t.strip().lower() for t in remove_tags.split(',') if t.strip())
                cleaned = []
                for line in imgtags.split('\n'):
                    tags = [t.strip() for t in line.split(',')]
                    tags = [t for t in tags if t.lower() not in to_remove]
                    cleaned.append(', '.join(tags))
                imgtags = '\n'.join(cleaned)

            if remove_character_tags or remove_artist_tags:
                drop = {TAG_TYPE_IDS[k] for k, on in (("character", remove_character_tags), ("artist", remove_artist_tags)) if on}
                types = fetch_tag_types(site, {t.strip() for t in imgtags.replace('\n', ',').split(',') if t.strip()}, api_credentials)
                imgtags = '\n'.join(', '.join(t for t in line.split(', ') if types.get(t.strip()) not in drop) for line in imgtags.split('\n'))

            if remove_bad_tags:
                bad_tags = load_bad_tags()
                if bad_tags:
                    cleaned_lines = []
                    for line in imgtags.split('\n'):
                        tags = [t.strip() for t in line.split(',')]
                        tags = [t for t in tags if t.lower() not in bad_tags]
                        for bad in bad_tags:
                            if '*' in bad:
                                prefix = bad.replace('*', '').lower()
                                tags = [t for t in tags if prefix not in t.lower()]
                        cleaned_lines.append(', '.join(tags))
                    imgtags = '\n'.join(cleaned_lines)

            
            if change_background != "Don't Change":
                bg_lines = imgtags.split('\n')
                processed_lines = []
                for line in bg_lines:
                    tags = [t.strip() for t in line.split(',')]
                    if change_background == "Add Background":
                        tags = [t for t in tags if t.lower() not in COLORED_BG]
                        addition = 'detailed_background, ' + random.choice(ADD_BG)
                    elif change_background == "Remove Background":
                        tags = [t for t in tags if t.lower() not in ADD_BG]
                        addition = 'plain_background, simple_background, ' + random.choice(COLORED_BG)
                    else:
                        tags = [t for t in tags if t.lower() not in COLORED_BG + ADD_BG]
                        addition = ''
                    if addition:
                        tags.append(addition)
                    processed_lines.append(', '.join(tags))
                imgtags = '\n'.join(processed_lines)

            
            if change_color != "Don't Change":
                color_lines = imgtags.split('\n')
                processed_lines = []
                for line in color_lines:
                    tags = [t.strip() for t in line.split(',')]
                    if change_color == "Colored":
                        tags = [t for t in tags if t.lower() not in BW_BG]
                    elif change_color == "Limited Palette":
                        tags.append('(limited_palette:1.3)')
                    elif change_color == "Monochrome":
                        tags.append('monochrome, greyscale, grayscale')
                    processed_lines.append(', '.join(tags))
                imgtags = '\n'.join(processed_lines)

            
            if convert_underscore:
                imgtags = imgtags.replace('_', ' ')

            
            if extra_text:
                imgtags = extra_text + '\n' + imgtags

            
            if add_good_tags:
                good_tags = load_good_tags()
                if good_tags:
                    imgtags = ', '.join(good_tags) + '\n' + imgtags

        if return_picture:
            referer = "https://gelbooru.com/" if site == "Gelbooru" else "https://rule34.xxx/"

            def _try_download(url_to_try, store=False):
                if not url_to_try:
                    return None
                try:
                    r = requests.get(url_to_try, timeout=5, headers={"User-Agent": "Mozilla/5.0", "Referer": referer})
                    if r.status_code == 200 and 'image' in (r.headers.get('content-type', '') or ''):
                        try:
                            im = Image.open(io.BytesIO(r.content))
                        except Exception:
                            im = None
                        if im is not None:
                            # Enforce size limits: skip the image if it exceeds either limit
                            if max_width > 0 and im.width > max_width:
                                print(f"[WARN] Skipping image, width {im.width} exceeds max_width {max_width}: {url_to_try}")
                                return None
                            if max_height > 0 and im.height > max_height:
                                print(f"[WARN] Skipping image, height {im.height} exceeds max_height {max_height}: {url_to_try}")
                                return None
                            if im.mode != "RGB":
                                im = im.convert("RGB")
                            if store:
                                self.image = im
                                self.file_url = url_to_try
                            return im
                except Exception:
                    pass
                return None

            def _refresh_and_retry():
                fresh_url = _refresh_file_url(self.post_id, api_credentials, site)
                if fresh_url and fresh_url != img_url:
                    print(f"[INFO] Refreshed cached image URL: {fresh_url}")
                    img = _try_download(fresh_url, store=True)
                    if img is not None:
                        old = list(self.last_prompt)
                        old[1] = fresh_url 
                        self.last_prompt = tuple(old)
                        self.file_url = fresh_url
                        self._save_cache()
                        return img
                return None

            if cached:
                if self.file_url == img_url and self.image is not None:
                    img = self.image
                else:
                    img = _try_download(img_url, store=True)
                    if img is None:
                        img = _refresh_and_retry()
                    if img is None:
                        print(f"[WARN] All download attempts failed for post {self.post_id}")
                        img = not_available_image()
            else:
                img_url = self.file_url
                img = _try_download(img_url, store=True)
                if img is None:
                    img = not_available_image()
            return (imgtags, imgurl, imgid, width, height, source, url, pil2tensor(img))
        else:
            empty_image = not_available_image()
            return (imgtags, imgurl, imgid, width, height, source, url, pil2tensor(empty_image))

class GelbooruID:
    _CACHE_KEY = "GelbooruID"

    def __init__(self):
        self.last_prompt = ""
        self.file_url = ""
        self.post_id = ""
        self.image = None
        self._load_cache()

    def _cache_path(self):
        return os.path.join(os.path.dirname(__file__), "gelbooru_prompt_cache.json")

    def _load_cache(self):
        path = self._cache_path()
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    data = json.load(f)
                cached = data.get(self._CACHE_KEY)
                if cached:
                    self.last_prompt = tuple(cached['last_prompt'])
                    self.file_url = cached['file_url']
                    self.post_id = cached.get('post_id', '')
            except Exception:
                self.last_prompt = ""
                self.file_url = ""
                self.post_id = ""

    def _save_cache(self):
        if not self.last_prompt:
            return
        path = self._cache_path()
        try:
            data = {}
            if os.path.exists(path):
                with open(path, 'r') as f:
                    data = json.load(f)
            data[self._CACHE_KEY] = {
                'last_prompt': list(self.last_prompt),
                'file_url': self.file_url,
                'post_id': self.post_id,
            }
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "post_id": ("STRING", {"default": "", "tooltip": "Numeric ID of the Gelbooru post to fetch"}),
                "max_width": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum width to limit received image to (0 = no limit)"}),
                "max_height": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 64, "display": "slider", "tooltip": "Maximum height to limit received image to (0 = no limit)"}),
                "use_last_prompt": ("BOOLEAN", {"default": False, "tooltip": "Reuse the previous API response without making a new request"}),
                "return_picture": ("BOOLEAN", {"default": False, "tooltip": "Download the post's image and output as IMAGE tensor"}),
            },
        }
        
    RETURN_TYPES = ("STRING","STRING","STRING", "INT", "INT", "STRING","IMAGE")
    RETURN_NAMES = ("imgtags","imgurl","imgid","width", "height", "source","IMAGE")
    OUTPUT_TOOLTIPS = (
        "All tags of the fetched post, comma-separated",
        "Direct file URL of the image",
        "Post ID on the image board",
        "Width of the image in pixels",
        "Height of the image in pixels",
        "Source website URL of the post",
        "Image tensor (only populated when return_picture is enabled)",
    )
    FUNCTION = "get_value"
    CATEGORY = "Gelbooru"
  
    def get_value(self, post_id, max_width=0, max_height=0, use_last_prompt=False, return_picture=False):
        cached = use_last_prompt and self.last_prompt != ""
        if cached:
            imgtags, imgurl, imgid, width, height, source = self.last_prompt
            img_url = self.file_url
            if not self.post_id:
                self.post_id = imgid.split('\n')[0] if imgid else ""
        else:
            url = "https://gelbooru.com/index.php?page=dapi&s=post&q=index&id="+post_id+"&json=1"
            time.sleep(0.1)
            posts = requests.get(url).json()["post"]

            # Skip posts that exceed the size limit using the API's own width/height
            # metadata, so an oversized image never reaches the output URL at all.
            if max_width > 0 or max_height > 0:
                filtered_posts = []
                for post in posts:
                    pw = int(post.get("width", 0) or 0)
                    ph = int(post.get("height", 0) or 0)
                    if max_width > 0 and pw > max_width:
                        print(f"[INFO] Skipping post {post.get('id')}: width {pw} exceeds max_width {max_width}")
                        continue
                    if max_height > 0 and ph > max_height:
                        print(f"[INFO] Skipping post {post.get('id')}: height {ph} exceeds max_height {max_height}")
                        continue
                    filtered_posts.append(post)
                posts = filtered_posts

            imgtags = '\n'.join(post.get("tags", "").replace(" ", ", ") for post in posts)
            imgurl = '\n'.join(post.get("file_url", "") for post in posts)
            imgid = '\n'.join(str(post.get("id", "")) for post in posts)
            width = '\n'.join(str(post.get("width", 0)) for post in posts)
            height = '\n'.join(str(post.get("height", 0)) for post in posts)
            source = '\n'.join(post.get("source", "") for post in posts)

            self.last_prompt = (imgtags, imgurl, imgid, width, height, source)
            self.file_url = imgurl.split('\n')[0] if imgurl else ""
            self.post_id = imgid.split('\n')[0] if imgid else ""
            self._save_cache()

        if return_picture:
            referer = "https://gelbooru.com/"

            def _try_download(url_to_try, store=False):
                if not url_to_try:
                    return None
                try:
                    r = requests.get(url_to_try, timeout=5, headers={"User-Agent": "Mozilla/5.0", "Referer": referer})
                    if r.status_code == 200 and 'image' in (r.headers.get('content-type', '') or ''):
                        try:
                            im = Image.open(io.BytesIO(r.content))
                        except Exception:
                            im = None
                        if im is not None:
                            # Enforce size limits: skip the image if it exceeds either limit
                            if max_width > 0 and im.width > max_width:
                                print(f"[WARN] Skipping image, width {im.width} exceeds max_width {max_width}: {url_to_try}")
                                return None
                            if max_height > 0 and im.height > max_height:
                                print(f"[WARN] Skipping image, height {im.height} exceeds max_height {max_height}: {url_to_try}")
                                return None
                            if im.mode != "RGB":
                                im = im.convert("RGB")
                            if store:
                                self.image = im
                                self.file_url = url_to_try
                            return im
                except Exception:
                    pass
                return None

            def _refresh_and_retry():
                fresh_url = _refresh_file_url(self.post_id, "", "Gelbooru")
                if fresh_url and fresh_url != img_url:
                    print(f"[INFO] Refreshed cached image URL: {fresh_url}")
                    img = _try_download(fresh_url, store=True)
                    if img is not None:
                        old = list(self.last_prompt)
                        old[1] = fresh_url 
                        self.last_prompt = tuple(old)
                        self.file_url = fresh_url
                        self._save_cache()
                        return img
                return None

            if cached:
                if self.file_url == img_url and self.image is not None:
                    img = self.image
                else:
                    img = _try_download(img_url, store=True)
                    if img is None:
                        img = _refresh_and_retry()
                    if img is None:
                        print(f"[WARN] All download attempts failed for post {self.post_id}")
                        img = not_available_image()
            else:
                img_url = self.file_url
                img = _try_download(img_url, store=True)
                if img is None:
                    img = not_available_image()
            return (imgtags, imgurl, imgid, width, height, source, pil2tensor(img))
        else:
            empty_image = not_available_image()
            return (imgtags, imgurl, imgid, width, height, source, pil2tensor(empty_image))


NODE_DISPLAY_NAME_MAPPINGS = {
    "GelbooruRandom": "Gelbooru (Random)",
    "GelbooruID": "Gelbooru (ID)",
    "UrlsToImage": "UrlsToImage",
}
