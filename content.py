"""TikTok content generation — captions, hooks, CTAs, and hashtags.

Generates TikTok-optimized captions from product metadata.
Shorter and punchier than Pinterest descriptions.
Also handles niche content (nostalgia, horror) prompt picking + caption building.
"""

import json
import random
from pathlib import Path

# ── Hook Templates ───────────────────────────────────────────────────────────
# First line of the caption — grabs attention in the feed

_HOOKS = {
    "dress": [
        "This dress is everything",
        "Need this dress in my life",
        "Obsessed with this find",
        "The dress of the season",
        "Wait till you see this dress",
        "This Amazon dress is a 10/10",
        "Found the perfect dress",
    ],
    "shoes": [
        "These shoes though",
        "Shoe goals right here",
        "Found the cutest shoes on Amazon",
        "Obsessed with these",
        "Need these in every color",
        "The shoes everyone's been asking about",
    ],
    "bag": [
        "This bag is a must-have",
        "Bag obsessed",
        "The cutest Amazon find",
        "This bag looks way more expensive than it is",
        "Purse perfection",
    ],
    "jewelry": [
        "This jewelry is stunning",
        "The prettiest pieces",
        "Jewelry finds that look expensive",
        "Obsessed with these accessories",
        "Found the prettiest jewelry on Amazon",
    ],
    "top": [
        "This top is so cute",
        "Closet staple alert",
        "The cutest Amazon top",
        "This is about to sell out",
        "Need this in every color",
    ],
    "default": [
        "Amazon find alert",
        "You need to see this",
        "Obsessed with this find",
        "This is a must-have",
        "Wait for it...",
        "Found the best thing on Amazon",
        "Stop scrolling — you need this",
    ],
}

# ── CTA Templates ────────────────────────────────────────────────────────────
# Call-to-action at the end

_CTAS = [
    "Save this for later!",
    "Link in bio!",
    "Would you wear this? Comment below!",
    "Double tap if you love it",
    "Tag someone who needs this",
    "Follow for more finds!",
    "Save + share with a friend!",
    "Comment YES if you want the link!",
    "Drop a heart if you'd buy this",
]

# ── Hashtag Pools ────────────────────────────────────────────────────────────
# Mix of category-specific + trending general hashtags

_CATEGORY_HASHTAGS = {
    "dress": ["#Dresses", "#DressUp", "#OOTD", "#SummerDress", "#WeddingGuest"],
    "shoes": ["#Shoes", "#ShoeAddict", "#Sneakers", "#Heels", "#ShoeLover"],
    "bag": ["#Bags", "#Purse", "#Handbag", "#BagLover", "#Accessories"],
    "jewelry": ["#Jewelry", "#Accessories", "#Necklace", "#Earrings", "#JewelryTrends"],
    "top": ["#Tops", "#CuteTop", "#CasualOutfit", "#OOTD", "#ClosetStaples"],
    "pants": ["#Pants", "#Trousers", "#OOTD", "#CasualStyle", "#Bottoms"],
    "skirt": ["#Skirt", "#MiniSkirt", "#OOTD", "#FashionInspo", "#Feminine"],
    "jacket": ["#Jacket", "#Outerwear", "#LayeringLook", "#FallFashion", "#OOTD"],
    "activewear": ["#Activewear", "#GymOutfit", "#Athleisure", "#FitnessStyle", "#WorkoutLook"],
    "swimwear": ["#Swimwear", "#Bikini", "#BeachReady", "#SummerVibes", "#PoolDay"],
    "kitchen": ["#KitchenFinds", "#CookingHacks", "#KitchenGadgets", "#HomeChef", "#FoodPrep"],
    "home": ["#HomeDecor", "#HomeFavorites", "#ApartmentDecor", "#RoomInspo", "#Aesthetic"],
    "beauty": ["#Beauty", "#Skincare", "#Makeup", "#BeautyFinds", "#GlowUp"],
}

_UNIVERSAL_HASHTAGS = [
    "#AmazonFinds",
    "#TikTokMadeMeBuyIt",
    "#AmazonMustHaves",
    "#AmazonFashion",
    "#AmazonHaul",
    "#FoundItOnAmazon",
    "#FYP",
    "#ForYouPage",
    "#Viral",
    "#Trending",
]


# ── Caption Builder ──────────────────────────────────────────────────────────

def build_caption(
    title: str,
    product_type: str = "",
    style: str = "",
    occasion: str = "",
    features: str = "",
    extra_context: str = "",
) -> str:
    """Build a TikTok-optimized caption from product metadata.

    Structure:
        [Hook]
        [Body — optional style/feature callout]
        [CTA]

        [Hashtags]

    Target: 150-300 characters (before hashtags).
    """
    ptype = product_type.lower().strip() if product_type else "default"

    # Pick hook
    hooks = _HOOKS.get(ptype, _HOOKS["default"])
    hook = random.choice(hooks)

    # Build optional body
    body_parts = []
    if style:
        body_parts.append(f"Love the {style.lower()} vibe")
    if features:
        feat_list = [f.strip() for f in features.split(",") if f.strip()]
        if feat_list:
            body_parts.append(f"has {feat_list[0]}")
    if occasion:
        occ = occasion.lower()
        body_parts.append(f"perfect for {occ}")

    body = " — ".join(body_parts) if body_parts else ""

    # Pick CTA
    cta = random.choice(_CTAS)

    # Assemble text (before hashtags)
    lines = [hook]
    if body:
        lines.append(body.capitalize() if not body[0].isupper() else body)
    if extra_context:
        lines.append(extra_context)
    lines.append(cta)

    text = "\n".join(lines)

    # Build hashtags
    hashtags = build_hashtags(ptype)

    return f"{text}\n\n{hashtags}"


def build_hashtags(product_type: str = "default", count: int = 8) -> str:
    """Build a hashtag string mixing category + universal tags."""
    ptype = product_type.lower().strip()

    category_tags = _CATEGORY_HASHTAGS.get(ptype, [])
    universal_tags = list(_UNIVERSAL_HASHTAGS)

    # Pick ~3 category + ~5 universal, shuffled
    cat_pick = random.sample(category_tags, min(3, len(category_tags)))
    uni_pick = random.sample(universal_tags, min(count - len(cat_pick), len(universal_tags)))

    all_tags = cat_pick + uni_pick
    random.shuffle(all_tags)

    return " ".join(all_tags[:count])


def caption_for_amazon(title: str, attrs: dict) -> str:
    """Convenience: build caption from Amazon product title + extracted attributes."""
    return build_caption(
        title=title,
        product_type=attrs.get("type", ""),
        style=attrs.get("style", ""),
        occasion=attrs.get("occasion", ""),
        features=attrs.get("features", ""),
    )


# ── Niche Content System ────────────────────────────────────────────────────

_DATA_DIR = Path(__file__).resolve().parent / "data"
_NICHE_CACHE: dict[str, dict] = {}


def _load_niche_data(niche: str) -> dict:
    """Load and cache niche prompt data from data/niche_{niche}.json."""
    if niche in _NICHE_CACHE:
        return _NICHE_CACHE[niche]

    path = _DATA_DIR / f"niche_{niche}.json"
    if not path.exists():
        raise FileNotFoundError(f"Niche data not found: {path}")

    data = json.loads(path.read_text(encoding="utf-8"))
    _NICHE_CACHE[niche] = data
    return data


def reload_niche_data(niche: str) -> dict:
    """Force-reload niche data (e.g. after editing prompts)."""
    _NICHE_CACHE.pop(niche, None)
    return _load_niche_data(niche)


def pick_niche_prompt(niche: str, used_ids: list[str] | None = None) -> dict:
    """Pick a random unused prompt for a niche.

    Args:
        niche: "nostalgia" or "horror"
        used_ids: List of prompt IDs already used (for dedup)

    Returns:
        dict with keys: id, text, background_url, background_local, tags
    """
    data = _load_niche_data(niche)
    prompts = data.get("prompts", [])
    if not prompts:
        raise ValueError(f"No prompts found for niche: {niche}")

    used = set(used_ids or [])

    # Filter to unused prompts
    available = [p for p in prompts if p.get("id") not in used]

    # If all used, reset and pick from all
    if not available:
        available = prompts

    return random.choice(available)


def build_niche_caption(niche: str, prompt: dict) -> str:
    """Build a niche-specific caption from a prompt.

    Uses caption_templates from the niche JSON, filling in {prompt_text} and {tags}.
    """
    data = _load_niche_data(niche)
    templates = data.get("caption_templates", ["{prompt_text}\n\n{tags}"])

    template = random.choice(templates)

    prompt_text = prompt.get("text", "")
    tags = prompt.get("tags", [])
    tags_str = " ".join(tags) if isinstance(tags, list) else str(tags)

    caption = template.replace("{prompt_text}", prompt_text).replace("{tags}", tags_str)
    return caption


def get_used_prompt_ids(niche: str, post_history: list[dict]) -> list[str]:
    """Extract prompt IDs already used from post history for a given niche."""
    ids = []
    for post in post_history:
        if post.get("niche") == niche and post.get("prompt_id"):
            ids.append(post["prompt_id"])
    return ids
