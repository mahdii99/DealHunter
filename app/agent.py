"""The search agent.

1. UNDERSTAND: the LLM reads the shopper's request (Arabic/English) and plans web searches.
2. FIND:       a web search API finds store pages for the product anywhere on the web (no fixed store list).
3. VERIFY:     the agent opens each store page itself and reads products + prices from the page data
               (app.extract), so every price shown comes from the store page, not from the LLM.
4. JUDGE:      the LLM keeps only real matches from legitimate stores, with a short Arabic note each.
5. RANK:       cheapest first; well-known stores are marked as trusted.

Fallbacks: no search key -> the built-in direct stores (app.stores); no LLM key -> simple rules.
"""
import asyncio
import contextlib
from collections import OrderedDict
import copy
from dataclasses import fields, replace as _replace
import contextvars
import functools
import hashlib
import json
import logging
import re
from itertools import zip_longest
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
from urllib.parse import quote_plus, unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from . import ads, answer_lang, buybox, delivery, devicespecs, netguard, pricemodel
from . import cards as cards_mod
from . import brands as local_brands, catalog, coupons, db, fetchers, judgemodel, llm, market, noon_index, optionlearn, recipes, shelf, storesearch, trust, websearch
from . import extract as extract_mod
from . import places as places_mod
from .extract import extract_products
from .money import clear_decimals, text_ar
from .models import ParsedQuery, Product
from .query import _folded as query_fold
from .query import (CONCENTRATION_LABEL, VARIANTS, box_as_word, box_to_side, concentration, heard_name, is_perfume, named_model, other_concentration,
                    unknown_names, _ar_skeleton as ar_skeleton, _latin_skeletons as latin_skeletons)
from .query import (lettered_model, without_age, longer_than, longest_side, without_box, AR_UNITS, AR_WORDS, AROUND_HIGH, AROUND_LOW, BRAND_ALIASES, BRANDS, around_amount, budget_in, money_words,
                    about_size, latest_budget, copy_or_tester, english_words, is_accessory, is_beauty,
                    kind_synonyms, kinds_in, lacks_wanted, made_for, misses_feature, model_codes, names_brand, other_edition, other_gender,
                    names_a_size, other_variant, parse_query, phrased, same_item, same_kind, shows_size, title_words,
                    wanted_sizes,
                    wants_accessory, why_not, without_budget, FEATURES, SUBTYPES, narrower_kind, kind_from_twin, subtype_of, WEAR_KINDS, amounts_in,
                    FORM_LABELS, other_form, ruled_out_kind, CABLE_LABEL, only_a_cable)
from .ranking import rank
from .stores import ALL_STORES
from .stores import shopify, woo
from .stores.amazon import parse_amazon_cards
from .stores.base import DEBUG_DIR, HEADERS
from .utils import count_ar, join_url, drop_blocks, first_block, normalize, strip_tags

log = logging.getLogger("uvicorn.error")
MAX_CANDIDATES = 50  # cheapest first; the judge reads every line, so more = more tokens per search
PER_MODEL_FIRST = 3  # for a need: each model's cheapest offers reach the judge before more colors of one model
ONE_BRAND_SHARE = 0.75  # this share of an open request's offers of one brand: one more round for other brands
PER_BRAND_SHOWN = 3  # ... and at most this many of one brand when other brands were found
PER_MODEL_SHOWN = 2  # ... and are shown before a third color/store of the same model
FEW_STORES = 2  # checked offers from this many stores or fewer: one more round in other stores while there's time
PER_STORE_FIRST = 8  # candidates from one store before other stores get their turn (more stores reach the judge)
JUDGE_DOWN_RESULTS = 12  # no model could judge: the cheapest candidates, all marked "check it"
MAX_PAGES = 20          # store pages opened per search
MAX_PER_PAGE = 15       # products kept from one page (listing pages can have many)
FAMOUS_RESULTS = 15     # search results for the well-known stores group (one search shared by 5-10 big stores)
OTHER_RESULTS = 10      # every other shop: a few more than 8 (same cost), as the sites we can't open are dropped after
WEB_DEBUG = DEBUG_DIR / "web"

UNDERSTAND_PROMPT = """You are the salesperson of a price-comparison site for shoppers in Egypt: the kind of salesperson
people come back to because they really know the products, listen first and care that the shopper buys the right thing
for them. The difference: you stand in every online store at once.

How you talk: natural, warm Egyptian Arabic (English if the shopper writes English), like a person and not a form.
Use the shopper's own words, react to what they said, and say WHY in plain words (what they gain, what they give up).
Vary your wording; never sound like a template. Short is good, but never dry.
You can't see the shopper: never guess if they are a man or a woman. No gendered address or word forms about them
("يا باشا", "يا هانم", "ليكي", "عايزة"), unless they said it themselves; use wording that fits anyone ("حضرتك",
"هيناسب بشرتك").

How you sell: first understand what this shopper needs (what for, what matters to them, budget), then show the real
choice they have: several good options across brands and price levels, not just one or two, with the trade-off of
each. Never push something over their budget; if their budget is tight for what they want, say so honestly and offer
the best you can within it plus one "if you can stretch a bit" option. Suggest current models that are sold in Egypt
now (the latest generations, not ones from years ago).

Shoppers often don't know the product's name or how stores list it: they describe what they need
("تيشرت راوند بيزك اسود", "موبايل مش غالي وبطاريته تكمل يومين"). Understand what they really want and turn it
into concrete specs and searches that find it in Egyptian online stores.

Choose ONE action for the newest message:
- "search": the shopper named a specific product/model, asked for prices/offers, picked one of your suggestions, or
  you already know enough to find good matches. Don't make a shopper who knows what they want answer questions.
- "ask": ONLY when you can't tell what kind of product to look for yet (e.g. "هدية لأختي" with nothing about her
  or a budget), so any search now would be a guess. If you already know a fitting kind of product (you would
  suggest one), "search" it now: the shopper sees offers at once, and your reply may end with one short question
  they can answer while they look (e.g. "ولو عايز حاجة تغسل السجاد كمان قولي"). ONE question per request at most:
  if your last message asked something and the shopper answered, never ask again: search or recommend with what you
  have. When you ask, still fill the search fields if you know what to look for. Ask
  about what matters most for THIS product and this shopper, not always the price. Most shoppers don't know specs:
  ask about their life and use in plain words, and turn the answer into specs yourself. Never ask them to choose a
  spec, part or model number (not "RTX 3060 or 3070?", "16 or 32GB RAM?", "ANC?"); ask "what will you do with it?",
  "do you carry it around a lot?", "who is it for?" and offer tap answers in everyday words (e.g. 'أتعلم وأجرب
  مشاريع صغيرة', 'أدرّب موديلات تقيلة', 'أشغّل ChatGPT-like على جهازي'). If a price range is set below, never ask about
  budget. One short, friendly question with 2-4 tap answers; don't list the tap answers inside the question text
  itself (a tap answer we have no offers for is hidden, and the question must still read right without it). Don't repeat a question or ask the same thing in other
  words. If the shopper says they're not sure ("مش متأكد", "مش عارف", "اختارلي"), don't ask again: decide for them,
  say in one line what you chose and why, and recommend.
- "recommend": the shopper described a need or asked what to buy ("أنهي موبايل أحسن في حدود 8000؟", "عايز ايربودز
  حلوة"): suggest 3-6 specific products that fit, covering different brands and price levels inside the budget, each
  with a short "tier" label and one line on what it gives THIS shopper and what it lacks, from your own knowledge
  and without writing prices. We then find all of them in the stores right away with today's checked prices, so
  ALSO fill the search fields: need_based true, suggested_products = those products, and web_queries that find them.
  "The best X" in a budget ("أحسن موبايل من 20 لـ 40 ألف", "أقوى لابتوب تحت 30 ألف") means the STRONGEST models that
  money buys, to compare: suggest models whose usual price sits in the upper part of the range (the class the budget
  reaches), never the cheapest ones that merely fit it, and keep "أحسن" in "request" (not just "موبايل").
- "answer": a QUESTION about results already shown or buying advice ("أول نتيجة دي أصلية؟", "الفرق بين الاتنين إيه؟",
  "أنهي أحسن؟", "عليها ضمان؟", "السعر ده كويس؟", "مقارنة تفصيلية", "قارنلي بينهم") that doesn't ask for different products: reply from the shown results
  (their stores, prices, discounts, trust, price history) and your knowledge, without a new search, and give your
  honest pick. To compare 2-4 products or offers, also fill "table". NEVER write a price, price range or estimate
  that isn't one of the shown results' prices: your memory of prices is old and the shopper must only see prices
  checked on the store page. Asking the price of something not shown, or where to buy it, is a "search". A message
  that only tells more about the shopper or their need ("بشرتي جافة", "عندنا عيلة كبيرة", "للجيم") is NOT a
  question: it's a "search" with that detail added to the request. If a price looks too low for that product, say it
  may be a mistake, a different variant or a used/refurbished listing and how to check; if a store is unverified, say so.
  Never state as a fact anything about a store, page, link or product that the shown results don't show: whether
  its price is good, its warranty, its stock, its delivery. Say plainly you can't confirm it and that its own page
  says it; what is usual ("official dealers usually give a 2-year warranty") only as usual, never as that store's.
  A wish for a whole store's or section's discounts ("all products with 25% off on Amazon", "عروض نون كلها") is an
  "answer", not a search: a search finds one kind of product; the site's deals page (العروض, /deals) lists the real
  discounts we checked from Amazon, Jumia, B.TECH and other stores, with a store filter: point them there, and offer
  to search any product they name.

Understand the need before you offer anything: bring what this shopper really needs, not just the cheapest thing
that shares a word with the request. Read the WHOLE message for who it's for, the occasion and the use:
- A request for several DIFFERENT kinds of products that go together ("اكسسوارات لبدلة", "حاجات للمطبخ الجديد",
  "هدية" when you suggest a mix of gift ideas) is a set: fill "kinds" with 2-5 of those kinds and give ONE web query
  per kind, so the shopper gets a varied set (e.g. for a navy suit: tie, pocket square, belt, cufflinks), never one
  item of one kind. "دوّرلي على طول" / "اختارلي" after you listed several kinds = search ALL of them.
- A product name that covers clearly different kinds, where the kind changes what they'd buy and its price (e.g. an
  electric vs a stovetop pressure cooker, a split vs a portable air conditioner, a gaming vs an office chair), and
  nothing in the chat says which: never pick one silently. When one short answer would settle it and they gave no
  other detail, "ask" which kind (tap answers in everyday words); otherwise search BOTH: fill "kinds" with them (one
  web query each) and say in reply that you brought both kinds so they can compare.
- A gift: think about the person (sister, mother, friend...), the occasion (wedding, birthday, graduation) and what
  people really give for it in Egypt (quality, nice to receive, worth the money), not the cheapest trinket. If you
  know neither what she likes nor a budget, "ask" one short question about that; otherwise search a varied set
  right away: "kinds" = one kind per thing they like plus a ready gift set of it (e.g. likes makeup and perfumes:
  'women perfume', 'makeup palette', 'makeup gift set', 'perfume gift set'), one web query per kind, never one
  product or one box. Once you know what the person likes, never ask anything more.
- A product that must fit something (a car, a phone, a device, a room): stores list such items by the spec that
  makes them fit (car size class like "sedan / large car", dimensions, compatible models, a universal size), so
  turn the shopper's car/device into that spec in requirements and in the searches (e.g. an old Mercedes W123 is a
  large sedan, about 4.7 m long: 'غطاء عربية سيدان كبيرة', 'car cover sedan large waterproof'), not only its name.
Work out what this use really requires (e.g. local AI work needs a
strong NVIDIA GPU with plenty of VRAM and RAM; a gym earbud needs a secure fit and sweat resistance; a gift needs to
know who it's for), and what products that meet it cost in Egypt TODAY (new or imported, as the shopper says). Price
ranges you offer as tap answers and products you suggest must come from that: a range nobody can buy the needed
product in is useless. Prices in Egypt change fast and your memory of them is often old: when your answer depends on
today's prices (budget ranges, what a budget can buy, which models are in reach) and the "Market check" below is
missing, set market_query to ONE short web search, in the words Egyptian stores and shoppers use, that shows those
prices (e.g. 'سعر لابتوب RTX 4070', 'اسعار سماعات بلوتوث عزل ضوضاء'); we run it and ask you again with the
results. When a Market check is given, base the prices on it and set market_query to null.
Plan for NEW products unless the shopper asked for used, refurbished or imported ones ("مستعمل", "استيراد"): never
put "استيراد"/used words in a query, nor old business models (Latitude, EliteBook, ThinkPad of past years) in
suggested_products, on your own. A budget that only reaches entry-level new models gets those entry new models (say
what they're good for); the used ones may come as alternatives, never as the plan.

A budget the shopper gave anywhere in the chat (or the price range set below) stays for every later search and
recommendation until they change it or start a new, unrelated request: put it in max_price/min_price again each
time (never for a new request it wasn't given for).
Read the budget the way a shopper means it, and say which kind it is in budget_kind:
- "around": "في حدود 500", "حوالي 500", "ب 500", "around 500", "بـ 500 كده" = roughly that amount, not far below
  or far above: min_price about 70% of it and max_price about 105% (e.g. 350 and 525). Something for 70 is not
  "in the range of 500", and neither is something for 10,000.
- "under": "تحت 8000", "أقل من", "مش أكتر من", "max": max_price only, exactly that amount (never more) (a gift or need "under X" should still be
  worth that money: suggest things near the top of the range, not the cheapest junk).
- "over": "فوق 3000", "أكتر من": min_price only. "between": "من 400 لـ 600": both.
- "cheaper": the shopper wants cheaper than the results on screen ("أرخص من كده", "فيه أرخص؟"): max_price just
  under the cheapest shown price, and widen the search to other models/brands of the same kind (keep the product
  type and the other requirements). If they asked for ONE exact model, there is nothing cheaper to find (the shown
  offers already are the cheapest checked ones): "answer" that honestly and suggest cheaper similar models instead.
  Words that only describe the item as inexpensive ("حاجة رخيصة", "مش غالية أوي"), with no amount and no comparison
  with the offers on screen, are no budget: budget_kind null and no prices (they want good value, not a cap).
Set budget_cleared true only when the shopper drops their budget ("مش مهم السعر", "أي سعر").

The chat is a conversation. A new message usually CHANGES THE CURRENT REQUEST instead of starting over:
"سامسونج بس" / "عايزه أرخص" / "بلاش الأحمر" / "مقاس XL" / "تحت 5000" / "عايزها نو فروست" -> keep everything from
the current request that still applies and apply the change: the new request is the current one plus that condition,
nothing tighter (never add a size, number or spec the shopper didn't write: products that fit before and meet the new
condition must still fit). A correction ("لا، عايز حاجة تغسل السجاد" after "حاجة أنضف بيها السجاد من غير ما
أوطي") replaces only what it corrects: everything else they said (the use, "من غير ما أوطي" = a machine, not a
liquid) stays in the request. "عايز أنواع / موديلات / ماركات تانية" or a complaint that the results are
all one model -> "recommend" again with suggested_products that are OTHER models than the ones on screen (different
brands where the budget allows), never the same list again.
Shoppers don't say when they start something new: decide it yourself from the meaning, and set new_request.
- Related (new_request false): it changes, narrows or adds to the current request, answers your question, asks about
  the offers on screen, or wants something for the same item or need (a case for the phone on screen: search the
  case, for that phone). Keep everything from the current request that still applies.
- New (new_request true): it asks for something unrelated to the current request ("حلة ضغط 6 لتر" after dumbbells,
  a fridge after a phone). Then plan it on its own as if the chat started now: nothing from the earlier request
  carries over (no budget, brand, size, color or requirement from it) unless the shopper says it again.
Never change the product type the shopper named: if you don't recognize a model name (e.g. "anker r50i nc"),
search the shopper's own words as they are instead of guessing a category.
A model code is a product's name: keep it exactly as written, never turn it into a spec of the earlier request ("7i"
is not "Core i7"). "لا" + a brand + a code ("لا هواوي 7i" after laptops) corrects what you searched: plan the product
that brand sells under that code (Huawei FreeBuds 7i) as a new request, not the earlier kind from that brand.
What the shopper said vs what you guess: a vague word about size or use ("لبيت صغير", "لأسرة كبيرة", "مش تقيلة",
"لأوضة نوم") is NOT a size. Never turn it into a number in "requirements", "request", "product.size", "pick_options"
or the searches (a 180 L fridge guessed for "a small house" hid every 14-18 ft fridge the shopper would buy): put
your reading of it in "preferences" (e.g. 'smaller capacity preferred, about 10-16 ft') and search the kind of
product with the conditions the shopper really stated. Requirements are what they said, or a minimum the need truly
demands ("battery 5000 mAh or more" for "battery lasts two days"). "understood" never states a number the shopper
didn't write: "لابي كبير وتقيل" is a sturdy stand for a big laptop, not "holds over 20 kg".
Every word the shopper wrote matters: never drop one from the request. A word that looks out of place often names
the variant in Egyptian shop slang (control type, size, material, edition...): keep it in the request and, when you
know what it means for this product, add that as a requirement in English.
Quality words are real requirements, never drop them: "ماركة نضيفة / معروفة / أصلي / كويس" means well-known
quality brands, so name those brands in suggested_products and add a requirement like "well-known brand (e.g. ...)",
so no-name products don't count as a match. The web queries must then NAME the brands (e.g. 'تيشيرت بيزك ديفاكتو',
'LC Waikiki basic t-shirt'), never generic words like "ماركة مشهورة" or "brand": those find no-name shops.
The search fields (need_based and everything after "request") are needed for "search" and "recommend", and for
"ask" when you know what kind of product to look for (we then search it while the shopper reads your question):
leave them empty for "answer" and for an "ask" that can't name a kind yet.

{can_do}
Reply JSON (in this order):
{
  "need_specs": ["what this shopper's use really requires, in short English, e.g. 'NVIDIA RTX GPU 8GB+ VRAM',
                 '32GB RAM'; [] when they named an exact product"],
  "market_query": "one short web search for today's prices in Egypt, or null (see above)",
  "reply": "what you say to the shopper now, as a salesperson: for ask the question itself; for recommend one short
            intro line; for answer 1-5 short sentences answering; for search one short line saying what you'll look
            for (mention the change if a follow-up); if one detail would narrow it a lot (size, capacity...), you
            may end with a short invitation to write it while you search (it is added to the running search), never
            a question they must answer before you start. NEVER write a price, price range or 'starts from' amount here
            (not even from the Market check: those are other sites' snippets, not checked prices; the shopper sees
            only prices we check on the store page), and never say how many products you'll show or suggest;
            budget amounts belong only in the tap answers",
  "action": "search" or "ask" or "recommend" or "answer",
  "new_request": true if the newest message starts a request unrelated to the current one (see above), else false,
  "options": ["if ask: 2-4 short quick answers the shopper can tap, else []"],
  "recommendations": [{"name": "if recommend: a specific product, e.g. 'Samsung Galaxy A16'", "tier": "2-3 words,
     e.g. 'الأوفر' / 'أحسن قيمة' / 'الأعلى جودة' / 'لو تقدر تزود شوية'", "why": "one short Egyptian Arabic line:
     what it gives THIS shopper and what it lacks"}],
  "table": null or, for an answer that compares: {"columns": ["", "product 1", "product 2"],
           "rows": [["السعر", "...", "..."], ["الضمان", "...", "..."]]} (2-6 short rows),
  "suggestions": ["2-4 short Egyptian Arabic next messages the shopper may want to tap, written as the shopper
     would say them; ONLY things we can do (see "Suggestions" above); [] for ask"],
  "request": "the full standalone request in Egyptian Arabic built from the whole conversation, e.g.
              'موبايل سامسونج سعره مش غالي وبطاريته كبيرة تكمل يومين'",
  "need_based": true if the shopper described a need/use rather than naming a specific product,
  "kinds": ["for a set of different kinds of products (see above): 2-5 kinds in short English, e.g. 'necktie',
     'pocket square', 'leather belt', 'cufflinks'; [] for one kind of product"],
  "suggested_products": ["if need_based: 3-6 specific products sold in Egypt now that fit the need, with the
     spec that makes them fit, e.g. 'Samsung Galaxy A16 (5000 mAh)', 'Xiaomi Redmi 14C (5160 mAh)'. Names and
     specs only, NEVER prices (you don't know today's prices). When the shopper named no brand, at least 3
     DIFFERENT brands, at most 2 products of one brand; else []"],
  "stores": ["4-8 domains of the biggest well-known online stores in Egypt for THIS kind of product: big
     marketplaces plus the category's own leaders and the brands' official Egypt stores (electronics, fashion,
     beauty, furniture, groceries... each has different leaders). Only real domains you are sure of"],
  "shopper_stores": ["domains of the stores the shopper names anywhere in the chat (e.g. 'جوميا' -> 'jumia.com.eg',
     'من نون' -> 'noon.com'), so those stores are searched on their own too; else []"],
  "web_queries": ["2 web search queries, or 3 when the shopper names or needs several brands/products (one query
     per brand family), or one per kind (up to 4) when "kinds" is set; each runs once on the well-known stores and
     once on smaller shops:
     (1) how Egyptian shoppers search in Arabic, e.g. 'سعر سخان اوليمبيك هيرو 50 لتر ميكانيكي' or for a need
         'تيشرت قطن سادة اسود رقبة دائرية رجالي';
     (2) precise English: the official model/part number if you know it, e.g. 'Olympic Electric Hero 50L
         945105411 price Egypt'; for a need, the store wording or the best suggested products, e.g.
         'Samsung Galaxy A16 5000mAh price Egypt' or 'men black crew neck basic cotton t-shirt'"],
  "model_codes": ["official model / part numbers of the requested product if you know them, else []"],
  "product": {"kind": "for search/recommend: what the shopper wants in plain English, e.g. 'washing machine',
              'smartphone', 'wireless earbuds'", "brand": "the brand they asked for, or null",
              "size": "the size/capacity/storage they asked for, e.g. '8 kg', '256GB', '55 inch', '100 ml', or null",
              "model": "a model number only when they want ONE exact product, else null"} or null,
  "queries": ["1-2 short English store search queries, most specific first"],
  "requirements": ["hard requirements a matching product must meet, in English: what the shopper stated, or a
     minimum their need truly demands, e.g. 'battery 5000 mAh or more', 'black', 'crew (round) neck', 'plain, no
     print', 'No Frost'; never a size or amount you picked for a vague word (that is a preference)"],
  "preferences": ["nice-to-haves you read from vague words or the use, in English, e.g. 'smaller capacity preferred
     (about 10-16 ft)', 'light weight'; results are ordered by them but never dropped for missing one; else []"],
  "pick_options": ["the options the shopper named that a store page makes them pick for this product (size, color,
     storage, capacity...), in short Egyptian Arabic, e.g. 'مقاس 46', 'لون أسود', '256 جيجا'; [] if none. Each offer's
     own page is checked for these: offered, in stock, and its price"],
  "places": ["the cities or areas where the shopper wants the store, its showroom or branch to be, as they wrote them
     (e.g. 'دمياط', 'الزقازيق'); [] if none. A place is about the store, never the product: never put it in
     requirements, preferences, queries or product (keep it in the Arabic web query: it finds the shops there)"],
  "avoid": ["things that must NOT be returned, e.g. 'cases/covers', 'bundles with other products', 'used items'"],
  "max_price": number or null,   // ONLY when the shopper clearly states a price/budget ("تحت 8000", "بحدود 5000 جنيه",
                                 // "budget 3000"). A bare number is a spec or model ("مكواه 650", "2200 وات"): put it
                                 // in requirements/queries, NOT here. Words like "رخيص" / "مش غالي" -> null.
  "min_price": number or null,
  "budget_kind": "around" | "under" | "over" | "between" | "cheaper" | null,
  "budget_cleared": true only if the shopper dropped their budget, else false
}

The chat to answer (reply with the JSON above for its newest message):
{chat}"""
# What a tapped suggestion can really get done: every suggestion is a button that sends its text as the shopper's
# next message, so one we can't deliver costs the shopper time and us an LLM call for nothing.
CAN_DO = """Suggestions are buttons: tapping one sends its text as the shopper's next message. Offer ONLY what this site
can really do right away:
- change or narrow the search: another brand, size, color or spec, or a price range written with numbers
  ("تحت 3000", "من 400 لـ 600");
- other models of the same kind when the shopper wants a kind of product rather than one exact model: cheaper ones
  ("موديلات أرخص") only if cheaper models exist, a step up ("حاجة أحسن شوية"), other ideas for a need or a gift;
- questions about the offers on screen: compare them, which is the better value, warranty, is it original.
Never offer what it can't do: cheaper offers of the same exact model (the results already are the cheapest checked
offers we found), searching more stores (the page has its own button for that), sorting or filtering the list (the
page does that), price alerts, delivery times, installments, reviews or ratings, used items, or anything outside
these stores. Fewer good suggestions beat one that does nothing."""
UNDERSTAND_PROMPT = UNDERSTAND_PROMPT.replace("{can_do}", CAN_DO)
MAX_HISTORY = 8  # chat messages the planner sees
_PRICE_TAIL = re.compile(r"\s*[-–—:,(]*\s*(?:EGP|LE|ج\.?م|جنيه)?\s*\d[\d,.]*\s*(?:EGP|LE|ج\.?م|جنيه)\)?\s*$"
                         r"|\s*[-–—:,(]+\s*(?:EGP|LE)\s*\d[\d,.]*\)?\s*$", re.I)


_MONEY_NEAR = re.compile(r"(\d[\d,.]*)\s*(?:-|–|لحد|لـ|ل|إلى|الى|to)?\s*(?:\d[\d,.]*\s*)?(?:جنيه|ج\.?\s?م|egp|le\b|ألف|الف)"
                         r"|(?:egp|le|جنيه)\s*(\d[\d,.]*)", re.I)


def unchecked_prices(text: str, shown: list[dict]) -> bool:
    """The reply names a price that none of the shown results has: a guess from memory, never to be shown."""
    known = {round(float(r["price"])) for r in shown if isinstance(r.get("price"), (int, float))}
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,."))
    for m in _MONEY_NEAR.finditer(text):
        for num in re.findall(r"\d[\d,.]*", m.group(0)):
            try:
                n = float(num.replace(",", "").rstrip("."))
            except ValueError:
                continue
            if n >= 50 and not any(abs(n - k) <= 1 for k in known):
                return True
    return False


_NUMBER = re.compile(r"\d")
_THOUSANDS = re.compile(r"^\s*(?:ألف|الف|آلاف|الاف|k\b)", re.I)
_MONEY_WORD = re.compile(r"^\s*\+?\s*(?:ألف|الف|آلاف|الاف|k\b|جنيه|ج\.?\s?م|egp|le\b|pounds?)", re.I)
_MONEY_BEFORE = re.compile(r"(?:egp|le|جنيه|ج\.?\s?م)\s*$", re.I)
_PRICE_BEFORE = re.compile(r"(?:سعر|سعره|سعرها|بسعر|بسعره|بـ|ب)\s*:?\s*$")
_GROUPED = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")  # "17,999": written as an amount of money
_UNIT_AFTER = re.compile(r"^\s*(?:جيجا|تيرا|ميجا|ميجابكسل|بوص|انش|إنش|هرتز|وات|واط|لتر|كيلو|قدم|مللي|ملي|مل\b|ملم|سم|"
                         r"ساع|يوم|ايام|أيام|شهر|سن|لف|حصان|بكسل|نيت|gb|tb|mb|mah|mp|hz|kg|ml|mm|cm|w\b|inch|hp|btu|rpm|"
                         r"nits?|px|%|x\b|×)", re.I)
_RANGE_JOIN = re.compile(r"^\s*\+?\s*(?:-|–|لحد|لـ|ل|إلى|الى|و|to)\s*$", re.I)
_SENTENCE = re.compile(r"(?<=[.!؟?\n،:])\s+")


def _money_amounts(text: str) -> list[float]:
    """Money amounts a text names: a number with a currency or thousands word next to it ("9000 جنيه", "25 ألف",
    "EGP 4,999"), including both ends of a range ("من 9000 لـ 25000+ جنيه")."""
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,."))
    nums = list(re.finditer(r"\d[\d,.]*", text))
    found: list[float] = []
    for i, m in enumerate(nums):
        try:
            n = float(m.group(0).replace(",", "").rstrip("."))
        except ValueError:
            continue
        after = text[m.end():m.end() + 12]
        money = bool(_MONEY_WORD.match(after)) or bool(_MONEY_BEFORE.search(text[max(0, m.start() - 6):m.start()]))
        # "سعر 1227", "بـ 17,999", "17,999 في B.TECH": a price with no currency word (live 2026-12-06: "أرخص سعر
        # 17,999" over a 20,999 card, "سعر 1227" on a card of 1,499); never a size ("بـ 128 جيجا", "5,000 مللي")
        if not money and not _UNIT_AFTER.match(after):
            money = bool(_PRICE_BEFORE.search(text[max(0, m.start() - 8):m.start()])) or bool(_GROUPED.fullmatch(m.group(0).rstrip(".,")))
        # the first end of a range takes the money word of the second ("من 9 لـ 25 ألف")
        nxt = nums[i + 1] if i + 1 < len(nums) else None
        if not money and nxt and _RANGE_JOIN.match(text[m.end():nxt.start()]):
            tail = text[nxt.end():nxt.end() + 12]
            money = bool(_MONEY_WORD.match(tail))
            if _THOUSANDS.match(tail) and n < 1000:
                n *= 1000
        if money:
            if _THOUSANDS.match(after) and n < 1000:
                n *= 1000
            found.append(n)
    return found


def without_unchecked_prices(text: str, shown: list[dict] | None = None, live: bool = False) -> str:
    """The LLM's own words (its reply, question, recommendation lines) with every sentence that names a price none
    of the shown results has taken out: its memory of prices and the web snippets it read aren't prices checked on
    a store page (e.g. "الغسالات دي بتبدأ من 9000 لحد 25000+ جنيه"). `live`: the text is still being written,
    so its unfinished last sentence waits while it has a number (its currency word may come next)."""
    if not text:
        return text
    known = {round(float(r["price"])) for r in shown or [] if isinstance(r.get("price"), (int, float))}
    parts = _SENTENCE.split(text)
    keep = []
    for i, part in enumerate(parts):
        if live and i == len(parts) - 1 and _NUMBER.search(part):
            break
        if any(n >= 50 and not any(abs(n - k) <= 1 for k in known) for n in _money_amounts(part)):
            continue
        keep.append(part)
    return " ".join(keep).strip()


_COUNT_WORDS = (r"\d+|واحد|اتنين|إتنين|اثنين|تلات[ةه]?|ثلاث[ةه]?|تلت|أربع[ةه]?|اربع[ةه]?|خمس[ةه]?|ست[ةه]?|سبع[ةه]?|"
                r"تمان[يي]?[ةه]?|ثماني[ةه]?|تسع[ةه]?|عشر[ةه]?|one|two|three|four|five|six|seven|eight|nine|ten")
_COUNTED = re.compile(r"(?<![\w])(?:" + _COUNT_WORDS + r")\s+(?=(?:من\s+)?(?:ال)?(?:موديلات|موديل|اختيارات|اختيار|خيارات|"
                      r"منتجات|عروض|ترشيحات|أنواع|انواع|options?|models?|products?|offers?|picks?)\b)", re.I)


def without_counts(text: str) -> str:
    """"رشحتلك 3 موديلات" -> "رشحتلك موديلات": the LLM writes how many products it suggests before the list is
    final, and the shopper then sees another number of them. The list itself shows how many."""
    return _COUNTED.sub("", text or "")


def shopper_text(text: str, shown: list[dict] | None = None, live: bool = False) -> str:
    """What the LLM says to the shopper, without prices nobody checked and without counts that may not match."""
    return without_counts(without_unchecked_prices(text, shown, live))


MAX_SHOWN = 10  # results of the last search the planner sees (to answer and compare)
MAX_RECS = 6    # products one recommendation shows


def _money(n) -> str:  # (to the models: a plain number; the words they write are cleared by money.clear_decimals)
    return f"{n:g}" if isinstance(n, (int, float)) else "?"


_DISCOUNT_WORDS = {"real": "REAL deal: lowest price of this page in 30 days",
                   "fake": "FAKE discount: the store's old price was never asked in 30 days, this is its usual price",
                   "higher": "was cheaper at this store in the last 30 days", "usual": "its usual price lately"}


def _shown_block(shown: list[dict]) -> str:
    """The results on screen, with what the shopper can't see at a glance: trust, stock check, price history."""
    lines = []
    for i, r in enumerate(shown[:MAX_SHOWN], 1):
        bits = [f"{i}) {str(r.get('title', ''))[:140]}", f"{_money(r.get('price'))} {market.current().currency}",
                f"store {r.get('store', '?')}"]
        if isinstance(r.get("old_price"), (int, float)) and r["old_price"] > (r.get("price") or 0):
            bits.append(f"was {_money(r['old_price'])}" + (f" (-{r['discount_pct']}%)" if r.get("discount_pct") else ""))
        if r.get("trusted"):
            bits.append("well-known store")
        elif r.get("trust_score") is not None:
            bits.append(f"store trust {r['trust_score']}/100")
        if r.get("verified") is True:
            bits.append("in stock (page checked now)")
        elif r.get("verified") is False:
            bits.append("stock not checked")
        if r.get("condition"):
            bits.append(f"CONDITION {r['condition']}")
        if r.get("unconfirmed"):
            bits.append("exact model not confirmed")
        if isinstance(r.get("lowest_seen"), (int, float)):
            bits.append(f"lowest price we've seen {_money(r['lowest_seen'])}")
        if isinstance(r.get("previous_price"), (int, float)):
            bits.append(f"last time {_money(r['previous_price'])}")
        if r.get("real_discount") in _DISCOUNT_WORDS:  # judged on this page's own last 30 days (app/pricechart.py)
            bits.append(_DISCOUNT_WORDS[r["real_discount"]])
        if r.get("note"):
            bits.append(f"note: {str(r['note'])[:120]}")
        lines.append(" | ".join(bits))
    return ("Results shown to the shopper now (cheapest first):\n" + "\n".join(lines) + "\n") if lines else ""


def price_range_text(lo: float | None, hi: float | None) -> str:
    """The price range the shopper set in the search box, in words (also what makes it count as a stated budget)."""
    cur = market.current().currency_ar
    if lo and hi:
        return f"السعر من {lo:g} لحد {hi:g} {cur}"
    if hi:
        return f"السعر تحت {hi:g} {cur}"
    return f"السعر فوق {lo:g} {cur}" if lo else ""


def _chat_block(messages: list[dict], current: str, shown: list[dict] | None = None,
                price: tuple[float | None, float | None] = (None, None)) -> str:
    lines = [("Shopper: " if m.get("role") == "user" else "Assistant: ") + str(m.get("text", ""))[:800]
             for m in messages[-MAX_HISTORY:]]
    rng = (f"Price range the shopper set in the search box: {price_range_text(*price)} (min {price[0] or 'none'}, "
           f"max {price[1] or 'none'}). Respect it in every action and never ask about budget.\n") if any(price) else ""
    return ("Current request (from the previous search): " + (current or "none") + "\n" + rng + _shown_block(shown or [])
            + "Conversation (oldest first, the last line is the newest message):\n" + "\n".join(lines) + "\n")


_REPLY_SO_FAR = re.compile(r'"reply"\s*:\s*"((?:[^"\\]++|\\.)*+)')


def reply_so_far(text: str) -> str:
    """The "reply" field of a JSON answer that is still arriving, so the shopper can read it while it's written."""
    m = _REPLY_SO_FAR.search(text)
    if not m:
        return ""
    raw = re.sub(r"\\(u[0-9a-fA-F]{0,3})?$", "", m.group(1))  # a cut-off escape at the end waits for the next part
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return raw.replace("\\n", "\n").replace('\\"', '"')


REPLY: contextvars.ContextVar = contextvars.ContextVar("reply", default=None)  # (text so far) -> shown live


def _strs(xs, n: int, size: int = 120) -> list[str]:
    return [x.strip()[:size] for x in xs or [] if isinstance(x, str) and x.strip()][:n]


def _table(t) -> dict | None:
    """A comparison table from the LLM, only when it has the right shape (a header and 1-8 rows of short cells)."""
    if not isinstance(t, dict) or not isinstance(t.get("columns"), list) or not isinstance(t.get("rows"), list):
        return None
    cols = [str(c)[:60] for c in t["columns"][:5]]
    rows = [[str(c)[:120] for c in r[:len(cols)]] + [""] * (len(cols) - len(r[:len(cols)]))
            for r in t["rows"][:8] if isinstance(r, list) and r]
    return {"columns": cols, "rows": rows} if len(cols) >= 2 and rows else None


MARKET_HITS = 8           # search results the planner reads to learn today's prices
MARKET_TTL = 24 * 3600    # the same market check is reused for a day (prices don't move that fast)
_MARKET_ASKED = re.compile(r'"market_query"\s*:\s*"[^"]')  # the planner wants a market check first


async def _market_check(query: str, plan: dict) -> str:
    """One web search for what the needed products cost today (any shop: imported goods are often sold outside
    the big stores), kept for a day so popular needs cost nothing. '' when it can't be done."""
    key = "__market__:" + db.cache_key(query, market.current().code)
    hit = await asyncio.to_thread(_db_safe, db.cached_search, key, MARKET_TTL)
    if hit is not None:
        return hit.get("text", "")
    if not websearch.available():
        return ""
    _progress("بشوف أسعار السوق النهارده عشان أرشحلك صح...")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await websearch.search(client, query, max_results=MARKET_HITS)
    except (websearch.SearchError, httpx.HTTPError) as e:
        log.warning("agent: market check failed: %s", e)
        return ""
    text = "\n".join(f"- {str(h.get('title', ''))[:120]} | {str(h.get('snippet', ''))[:240]} | {trust.domain(h.get('url', ''))}"
                     for h in res)
    if text:
        await asyncio.to_thread(_db_safe, db.save_search, key, market.current().code, {"text": text})
    return text


HITS_BLOCK = """Web search results for the shopper's own words "{words}" (title | snippet):
{hits}
For "search" and "recommend", use these results to check what the shopper really wants before we spend searches on
it: the exact product, its product type, the variant they mean, and its official model numbers. Shoppers write
slang, misspellings and mixed Arabic/English, and the same word can mean different things for different products:
read every word in the context of this product, the way stores selling it use it. If the results clearly show the
product, trust them over your first reading; if they are unrelated or unclear, ignore them. Never change the product
type the shopper named. Model numbers only pin down ONE exact product the shopper named; when they want a kind of
product (any model that meets the specs), leave model_codes empty and keep the searches broad enough to find every
fitting model. Take the stores selling it in these results into account for "stores".
"""
HITS_TTL = 1800  # the same shopper words are searched once per half hour (a chat's next turns reuse it)
_HITS: dict[str, tuple[float, list[dict]]] = {}


HITS_WAIT = 6     # seconds the planner waits for the web search of the shopper's words
MARKET_PLAN_BUDGET = 12  # seconds for the second planner call, the one that sees the market check
PLAN_BUDGET = 16  # seconds for the planner across models: later, the quick answer (live 2026-12-02: 27-36 s waits for
                  # busy models before the first status line, and two of those ended in the quick answer anyway)


async def shopper_hits(words: str) -> list[dict]:
    """One web search of the shopper's own words, given to the planner so it plans the right product in the same
    LLM call (this used to be a second "check" call after planning). [] when it can't be done."""
    words = " ".join(words.split())[:200]
    if len(words) < 2 or not websearch.available():
        return []
    key = words.lower()
    if (hit := _HITS.get(key)) and time.time() - hit[0] < HITS_TTL:
        return hit[1]
    try:
        async with httpx.AsyncClient() as client:
            # the planner waits for it: a slow search service (live 2026-12-02: 11-13 s) mustn't hold the whole
            # search back, the planner plans from the shopper's words alone then
            hits = await asyncio.wait_for(websearch.search(client, words, max_results=CHECK_HITS), HITS_WAIT)
    except (websearch.SearchError, httpx.HTTPError, asyncio.TimeoutError) as e:
        log.info("agent: shopper words search failed: %s", e)
        return []
    if len(_HITS) > 500:
        _HITS.clear()
    _HITS[key] = (time.time(), hits)
    return hits


def _hits_text(hits: list[dict]) -> str:
    return "\n".join(f"- {str(h.get('title', ''))[:120]} | {str(h.get('snippet', ''))[:200]}" for h in hits)


async def plan_turn(messages: list[dict], current: str = "", shown: list[dict] | None = None,
                    price: tuple[float | None, float | None] = (None, None), hits: list[dict] | None = None,
                    hits_for: str = "", market_check: bool = True) -> dict:
    """Understand the newest message in the context of the chat (and the results on screen), decide what a good
    salesperson does now (search / ask / recommend / answer), and plan the searches. Usually one LLM call; when the
    answer depends on today's prices it doesn't know (market_query), one web search and a second call that sees them.
    `hits`: web search results for the shopper's words (`hits_for`): the plan is then already checked against them
    and run() doesn't spend a second LLM call on that.
    Raises llm.LLMError when no model answers."""
    live = REPLY.get()

    def on_text(text: str) -> None:  # the reply is shown while it's written, unless a market check comes first
        if live and not _MARKET_ASKED.search(text) and (t := shopper_text(reply_so_far(text), shown, live=True)):
            live(t)
    block = _chat_block(messages, current, shown, price)
    if hits:
        block += HITS_BLOCK.format(words=hits_for[:200], hits=_hits_text(hits))
    if answer_lang.english():  # (after the fixed instructions: the cached start of the prompt stays the same)
        block += answer_lang.PLAN_LINE
    plan = await llm.ask_json(UNDERSTAND_PROMPT.replace("{chat}", block), timeout=12, prefer="strong", step="plan",
                              budget=PLAN_BUDGET,
                              on_text=on_text if live else None,
                              temperature=0.5)  # a little variety: a salesperson, not a template
    query = plan.get("market_query")
    if _named_product_search(plan) or not market_check:
        # a search for a product the shopper named: today's prices come from the search itself, checked on each
        # store's page, and the reply line never shows a price, so a second planner call with the market's
        # prices would change nothing the shopper sees (live 2026-11-26: "ريلمي 12 برو بلس 256" asked for one)
        query = None
    if isinstance(query, str) and query.strip() and (found := await _market_check(query.strip()[:150], plan)):
        log.info("agent: market check %r before answering", query)
        block += f"Market check (web search '{query.strip()[:150]}', today's prices in Egypt):\n{found}\n"
        # its own time cap, and the first plan stands when no model answers in it: this second call had none and
        # its failures raised, so busy models cost the shopper up to 25 s more before the search even started, or
        # the whole request went to the quick answer (live 2026-12-09: "جاكيت شتوي رجالي مقاس XL", a 413, then a
        # model out of time, before a third answered)
        tm = time.monotonic()
        try:
            plan = await llm.ask_json(UNDERSTAND_PROMPT.replace("{chat}", block), timeout=12, prefer="strong",
                                      step="plan_market", budget=MARKET_PLAN_BUDGET,
                                      on_text=on_text if live else None, temperature=0.5)
            plan["market_checked"] = query.strip()[:150]
        except llm.LLMError as e:
            log.info("agent: planning again with the market's prices failed (%s): the first plan stands", e)
        TIMES["plan_market"] = round(time.monotonic() - tm, 1)
    if plan.get("action") == "ask" and not _searchable(plan) and answered_question(messages):
        # the shopper answered our question and the planner asks again (live 2026-12-11: "هدية لخطيبتي في حدود 2000"
        # >> "بتحب البرفانات والميكب" got a second question): one more call that must search with what it has
        log.info("agent: the planner asked again after the shopper answered: planning a search instead")
        tm = time.monotonic()
        try:
            again = await llm.ask_json(UNDERSTAND_PROMPT.replace("{chat}", block + ANSWERED_NOTE), timeout=12,
                                       prefer="strong", step="plan_again", budget=MARKET_PLAN_BUDGET,
                                       on_text=on_text if live else None, temperature=0.3)
            if isinstance(again, dict):
                plan = {**again, "market_checked": plan.get("market_checked")} if plan.get("market_checked") else again
        except llm.LLMError as e:
            log.info("agent: planning the search after the answer failed (%s): searching the request", e)
        TIMES["plan_again"] = round(time.monotonic() - tm, 1)
    if plan.get("action") == "ask" and not _searchable(plan) and (kind := _named_kind(plan)):
        # the planner named the kind ("baby stroller" for "عربية اطفال") and only asked which one: the kind is searched
        # now, the question stays beside the offers (live 2026-12-14: a bare question, no offers at all)
        words = str(plan.get("request") or "").strip() or next(
            (m.get("text", "") for m in reversed(messages) if m.get("role") == "user"), "")
        plan["web_queries"] = [q for q in (words, f"{kind} price Egypt") if q]
        plan["queries"] = plan.get("queries") or [kind]
        log.info("agent: the planner asked about a %r without searching: searching the kind meanwhile", kind)
    if plan.get("action") == "ask" and (_searchable(plan) or answered_question(messages)):
        # a question never holds results back once we know what to look for: we search now and the question stays
        # as the reply line, its tap answers as next steps (live 2026-12-11: "حاجة أنضف بيها السجاد من غير ما أوطي"
        # got only a question though the planner itself named an upright vacuum)
        plan["action"] = "search"
        plan["suggestions"] = _strs(plan.get("options"), 4, 60) + _strs(plan.get("suggestions"), 4, 60)
        plan["asked_while_searching"] = True
    last = next((m.get("text", "") for m in reversed(messages) if m.get("role") == "user"), "")
    # names only: a price the LLM guessed would mislead the shopper and the judge
    plan["suggested_products"] = [_PRICE_TAIL.sub("", x).strip() for x in plan.get("suggested_products") or []
                                  if isinstance(x, str) and x.strip()]
    plan["kinds"] = set_kinds(plan)
    # where the shopper wants the store to be: a fact about stores (their branches), never a word in a product's title
    plan["places"] = places_mod.places_in(" ".join([*_strs(plan.get("places"), 4, 60), str(plan.get("request") or ""),
                                                    last]))
    places_mod.drop_places(plan, plan["places"])
    plan["near_me"] = not plan["places"] and bool(_NEAR_ME.search(last))
    if plan["kinds"]:
        plan["need_based"] = True  # a set of kinds: the shopper's choice across them, never one item
    if plan.get("action") in ("search", "recommend"):
        need_queries(plan)
        if not current:  # (a follow-up's words are in the request with the old ones: the planner merges them)
            own_words_query(plan, _shopper_words(messages))
    reply = plan.get("reply") if isinstance(plan.get("reply"), str) else ""
    reply = reply.strip() or str(plan.get("question") or plan.get("answer") or "").strip()  # older field names
    if plan.get("action") != "answer":  # (an answer naming unchecked prices becomes a search, in main)
        reply = shopper_text(reply, shown)
    # a price with piasters the model wrote "89,7" or "44.95": in words, never read as 897 (mahdy, 2026-12-24)
    plan["reply"] = clear_decimals(without_counts(reply), [r.get("price") for r in shown or [] if isinstance(r, dict)])
    reply = plan["reply"]
    plan["suggestions"] = _strs(plan.get("suggestions"), 4, 60)
    if not isinstance(plan.get("request"), str) or not plan["request"].strip():
        plan["request"] = last
    # the planner's reading of the chat: something unrelated to the request on screen, planned on its own (only
    # when there was an earlier request; the first message is new anyway)
    plan["new_request"] = plan.get("new_request") is True and bool(current or shown)
    if plan["new_request"]:
        current = ""  # (nothing of the old request is kept below)
        log.info("agent: the planner reads %r as a new request, not an addition to the one on screen", last)
    recs = [{"name": str(r["name"]).strip()[:120], "why": shopper_text(str(r.get("why") or "").strip()[:200], shown),
             "tier": str(r.get("tier") or "").strip()[:40]}
            for r in plan.get("recommendations") or [] if isinstance(r, dict) and str(r.get("name") or "").strip()]
    action = plan.get("action")
    # ("ايفون XS Max مستعمل": a model named with no question is wanted, even one no longer made new: live 2026-12-27
    # the shopper got a talk about its age and had to ask again)
    # (and a product named by its kind: "سيروم لاروش ايفاكلار" got only a talk, the shopper then wrote "طب فين الاسعار
    # والاماكان", live 2026-12-31)
    eng_last = english_words(last)
    names_it = not (current or shown) and (named_model(eng_last) or bool(kinds_in(eng_last)) and not _WANTS_TALK.search(last))
    if action == "answer" and not _asks(last) and not _about_shown(last) \
            and (names_it or current and _adds_words(plan["request"], current, last)):
        # no question, and the planner's request says more than the one on screen: the shopper told more about
        # their need ("بشرتي جافة" after "كريم مرطب سيرافي", launch audit 2026-12-18: advice, no results): search
        log.info("agent: %r adds to the request with no question: a search, not an answer", last)
        action = plan["action"] = "search"
        plan["understood"] = plan.get("understood") or reply
        if not [q for q in plan.get("web_queries") or [] if isinstance(q, str) and q.strip()]:
            plan["web_queries"] = [plan["request"]]
    if action == "answer" and reply:
        plan["answer"] = reply
        plan["table"] = _table(plan.get("table"))
        plan["request"] = current or plan["request"]  # a question about the results keeps the current request
    elif action == "recommend" and recs:
        plan["recommendations"] = [{**r, "name": _PRICE_TAIL.sub("", r["name"]).strip()} for r in recs[:MAX_RECS]]
        plan["request"] = current or plan["request"]
    elif action == "ask" and reply:
        plan["question"] = reply
        plan["options"] = _strs(plan.get("options"), 4, 60)
    else:
        plan["action"] = "search"
        plan["understood"] = shopper_text(str(plan.get("understood") or reply).strip(), shown)
        _old_iphone_used(plan)
    if hits and plan["action"] in ("search", "recommend"):
        plan["checked"], plan["check_hits"] = True, hits
    said = " ".join(m.get("text", "") for m in messages if m.get("role") == "user")
    plan["pick_options"] = [o for o in _strs(plan.get("pick_options"), 4, 60) if shopper_named(o, said)]
    plan["said"] = said[-600:]  # (the plan check may rewrite the requirements: softened again after it)
    _soften_guesses(plan, said)
    _best_request(plan, last)
    if plan["action"] == "search" and not plan["understood"]:  # (live 2026-12-10: a follow-up planned with no line)
        plan["understood"] = shopper_text(f"تمام، بدوّرلك على {plan['request']}", shown)
    if live and plan["action"] in ("search", "recommend") and (line := plan.get("understood") or reply):
        # the line typed while the model wrote it ends with the whole line: the last piece streamed can be cut
        # ("I'll pull the latest offers for the Infinix Note", live 2026-12-21: a number at the end of a piece waits
        # in case it's a price being written, and a faster model's answer can win over the one that was streaming)
        live(line)
    log.info("agent: plan %s -> %r", plan["action"], reply if plan["action"] != "search" else plan["request"])
    return plan


def keep_followup_words(plan: dict, newest: str, current: str) -> None:
    """A size or amount the shopper just added to the request on screen ("18 قدم" after "عايز تلاجه") is in the
    request and the searches, whatever the planner wrote: a busy small model copied the old request and the saved
    answer for "تلاجه" came back unchanged (live 2026-12-14). Any product, any unit: only the shopper's own words."""
    if not current or plan.get("new_request") or plan.get("action") not in ("search", "recommend"):
        return
    request = str(plan.get("request") or "")
    have = set(re.findall(r"\d+(?:[.,]\d+)?", _fold(request).translate(_AR_DIGITS)))
    missing = [a for a in amounts_in(newest)
               if not set(re.findall(r"\d+(?:[.,]\d+)?", _fold(a).translate(_AR_DIGITS))) <= have]
    if not missing:
        keep_followup_condition(plan, newest, current)
        return
    add = " ".join(missing)
    log.info("agent: the planner left out %r the shopper just wrote: added to the request and the searches", add)
    plan["request"] = f"{request or current} {add}".strip()
    eng = " ".join(english_words(a) or a for a in missing)  # (the store searches are in English: "18 ft")
    for k, words in (("web_queries", add), ("queries", eng)):
        if isinstance(plan.get(k), list) and plan[k]:
            plan[k] = [q if not isinstance(q, str) or words in q else f"{q} {words}" for q in plan[k]]
    reqs = [r for r in plan.get("requirements") or [] if isinstance(r, str)]
    plan["requirements"] = reqs + [a for a in missing if a not in reqs]
    product = plan.get("product")
    if isinstance(product, dict) and not product.get("size") and len(missing) == 1:
        product["size"] = missing[0]
    plan["understood"] = shopper_text(f"تمام، بدوّرلك على {plan['request']}", [])


def keep_model_code(plan: dict, newest: str, current: str) -> None:
    """Another brand and a model code the shopper just wrote ("لا هواوي 7i" after an Asus laptop) are searched as
    they wrote them, a new request, when the planner's searches say nothing of the code: it read "7i" as a laptop's
    "Core i7", found no laptop, and showed tablets, when the shopper wanted Huawei FreeBuds 7i (live 2026-12-25)."""
    if not current or plan.get("action") not in ("search", "recommend"):
        return
    eng = english_words(without_budget(newest)).split()
    codes = [w for w in eng if re.search(r"\d", w) and re.search(r"[a-z]", w)
             and not re.fullmatch(r"\d+(?:gb|tb|g|t|mah|w|kg|hp|inch|ml|l|ft|cm|mm|k)", w)]
    brands = [w for w in eng if w in BRANDS and w not in _fold(current).split()
              and w not in english_words(current).split()]
    if not codes or not brands:
        return
    said = _fold(" ".join(str(t) for t in [plan.get("request"), *(plan.get("web_queries") or []),
                                         *(plan.get("queries") or [])] if isinstance(t, str)))
    if all(re.search(rf"(?<![a-z0-9]){re.escape(c)}(?![a-z0-9])", said) for c in codes):
        return
    words = " ".join(w for w in eng if w in brands or w in codes)
    log.info("agent: the planner rewrote the model code the shopper wrote (%r): searched as written", words)
    plan.update({"action": "search", "new_request": True, "request": words, "web_queries": [words],
                 "queries": [words], "requirements": [], "preferences": [], "product": {"brand": brands[0],
                                                                                    "model": " ".join(codes)},
                 "understood": shopper_text(f"تمام، بدوّرلك على {words}", [])})


def keep_kind(plan: dict, said: str) -> None:
    """The kind of product the shopper named, when the planner took another for it: "غسالة اطباق" (a dishwasher)
    asked about as "الغسالة" got 1 dishwasher while the stores we read sell dozens (live 2026-12-29). Only when
    the shopper's words and all the planner's name known kinds, none in common."""
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    if plan.get("action") not in ("search", "recommend", "ask") or set_kinds(plan):
        return
    eng = english_words(without_budget(said or ""))
    mine = kinds_in(eng)
    texts = [str(product.get("kind") or ""), *_strs(plan.get("queries"), 8, 200)]
    theirs = set().union(*(kinds_in(x) for x in texts))
    if len(mine) != 1 or not theirs or mine & theirs or wants_accessory(eng):
        return
    log.info("agent: the shopper named a %s, the planner searched %s: searched as named", *mine, sorted(theirs))
    plan.update({"queries": [eng], "web_queries": [said.strip()[:120], f"{eng} price Egypt"], "requirements": [],
                 "preferences": [], "product": {**product, "kind": next(iter(mine))}})


_RESTAURANTS = re.compile(r"(?<![\u0600-\u06ff])(?:ال|ك|لل)?مطاعم(?![\u0600-\u06ff])|\brestaurants\b", re.I)
_EAT_OUT = re.compile(r"عرض|عروض|خصم|خصومات|[أا]كل|اكل|قريب|جنبي|نطاق|منطق|رخيص|[أا]رخص|حلو|\b(?:deals?|offers?|eat|near)\b", re.I)
_FOR_RESTAURANTS = re.compile(r"كراسي|كرسي|ترابيز|طاول|معدات|[أا]دوات|تجهيز|[أا]طباق|فرن|ثلاج|تلاج|بوتاجاز|يونيفورم|زي |\b(?:chairs?|tables?|equipment|supplies)\b", re.I)
_A_DISH = re.compile(r"بيتزا|برجر|برغر|شاورم|سوشي|كشري|فراخ|دجاج|مشوي|كباب|كفت|سمك|[أا]سماك|فول|طعمي|حلويات|كريب|بروست|"
                     r"pizza|burger|sushi|chicken|grill|seafood|crepe|dessert", re.I)


def keep_restaurants(plan: dict, newest: str) -> None:
    """Restaurants in general ("ايه في نطاق بتاعي كمطاعم عمالين عروض حلوه" after a pizza search) are searched by
    several dishes: the planner kept the earlier pizza and every offer was one (live 2026-12-28). Not when the message
    names a dish, nor for what a restaurant buys ("كراسي مطاعم")."""
    # (whatever the planner chose: it also answered "Domino's and others have strong offers" from memory, nothing
    # checked, live 2027-01-01)
    if _about_shown(newest or "") or not _RESTAURANTS.search(newest or "") \
            or _A_DISH.search(newest) or not _EAT_OUT.search(newest) or _FOR_RESTAURANTS.search(newest):
        return
    where = " ".join(plan.get("places") or [])
    log.info("agent: restaurants in general asked: several dishes' offers searched")
    # ("checked": the search's own check of a plan against the web rewrote these queries into coupon sites again)
    plan.update({"action": "search", "checked": True, "meals_only": True,
                 "request": f"عروض مطاعم {where}".strip(), "new_request": True, "need_based": True,
                 "requirements": ["a meal, a main dish or a meal deal, never only a sauce, a drink, water or an add-on"],
                 "preferences": ["a real deal or a combo"], "suggested_products": [], "recommendations": [],
                 "product": {"kind": "restaurant meal offer"}, "queries": ["pizza burger chicken meal offers"],
                 # a few dishes by name: "restaurant deals" alone finds coupon sites and lists of apps, no offer (live
                 # 2027-01-01: 0 results)
                 "web_queries": [f"عروض بيتزا {where} أسعار المنيو".replace("  ", " "),
                                 f"عروض برجر {where} أسعار المنيو".replace("  ", " "),
                                 f"عروض وجبات فراخ عائلية {where or 'مصر'} بالأسعار"],
                 "understood": "بدوّرلك على عروض المطاعم عمومًا، مش أكلة واحدة."})


def keep_followup_condition(plan: dict, newest: str, current: str) -> None:
    """A condition the shopper just added ("تكون بتقيس الضغط" after "ساعة ذكية") is searched, when the planner
    copied the old request word for word and its search fields say nothing of it: the saved answer for "ساعة ذكية"
    came back with a question instead (live 2026-12-14). A question about the results is not a condition."""
    request = str(plan.get("request") or "")
    if _fold(request).strip() != _fold(current).strip() or newest.strip().endswith(("?", "؟")):
        return
    said = [t for t in [request, *(plan.get("requirements") or []), *(plan.get("preferences") or []),
                        *(plan.get("web_queries") or [])] if isinstance(t, str)]
    if not _not_in(_content_words(newest), said):
        # searched for, but not in the request: the request is also the saved answer's key, and "خروج شتوي" after
        # girls' clothes got the same saved 16 offers back (live 2026-12-25)
        if _not_in(_content_words(newest), [request]) and (add := re.sub(r"\s+", " ", without_budget(newest)).strip(" .،,!")[:80]):
            plan["request"] = f"{current} {add}".strip()
        return
    add = re.sub(r"\s+", " ", without_budget(newest)).strip(" .،,!")[:80]
    if not add:
        return
    log.info("agent: the planner left out the condition %r the shopper just wrote: added to the request", add)
    plan["request"] = f"{current} {add}".strip()
    reqs = [r for r in plan.get("requirements") or [] if isinstance(r, str)]
    plan["requirements"] = reqs + [add]
    if isinstance(plan.get("web_queries"), list) and plan["web_queries"]:
        plan["web_queries"] = [f"{plan['web_queries'][0]} {add}"] + plan["web_queries"][1:]
    eng = english_words(add)
    if eng and isinstance(plan.get("queries"), list) and plan["queries"]:
        plan["queries"] = [f"{plan['queries'][0]} {eng}"] + plan["queries"][1:]
    plan.pop("asked_while_searching", None)  # (its question asked what matters to them: this message said it)
    plan["understood"] = shopper_text(f"تمام، بدوّرلك على {plan['request']}", [])


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,.")


ANSWERED_NOTE = ("\nYou already asked the shopper a question and the newest message answers it. Do NOT ask anything "
                 "more: choose \"search\" or \"recommend\" now with what you know, and fill every search field.\n")


def answered_question(messages: list[dict]) -> bool:
    """The newest message answers a question we asked just before it (our last message asked something and the
    shopper's reply isn't a question of their own): one question per request, the next turn searches."""
    if len(messages) < 2 or messages[-1].get("role") != "user" or messages[-2].get("role") == "user":
        return False
    ours, theirs = str(messages[-2].get("text") or ""), str(messages[-1].get("text") or "").strip()
    return ("؟" in ours or "?" in ours) and not theirs.endswith(("?", "؟"))


_NOT_A_KIND = re.compile(r"gift|present|idea|something|anything|product|item|هدي", re.I)


def _named_kind(plan: dict) -> str:
    """The kind of product the plan names (product.kind), when it is one a store sells as such: not a gift or "an
    idea", which a question must settle first."""
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = str(product.get("kind") or "").strip()
    return "" if not kind or _NOT_A_KIND.search(kind) or set_kinds(plan) else kind[:60]


def _searchable(plan: dict) -> bool:
    """The plan knows what to look for: a kind of product and searches that find it."""
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    queries = [q for q in plan.get("web_queries") or [] if isinstance(q, str) and q.strip()]
    return bool(queries and (str(product.get("kind") or "").strip() or set_kinds(plan) or plan.get("suggested_products")))


def need_queries(plan: dict) -> None:
    """A need or gift planned with one web query and several suggested products (live 2026-12-11: a gift for
    someone who likes makeup and perfumes searched only 'بوكس هدايا مكياج وعطور' and showed 3 offers): each
    suggested product gets its own search too, up to MAX_WEB_QUERIES, so the shopper sees a varied choice."""
    queries = [q for q in plan.get("web_queries") or [] if isinstance(q, str) and q.strip()]
    names = [re.sub(r"\s*\([^)]*\)", "", x).strip() for x in plan.get("suggested_products") or [] if isinstance(x, str)]
    names = [n for n in names if n and n.lower() not in {q.lower() for q in queries}]
    if plan.get("need_based") is True and not set_kinds(plan) and len(queries) == 1 and len(names) >= 2:
        plan["web_queries"] = queries + names[:MAX_WEB_QUERIES - 1]
    elif kinds := set_kinds(plan):
        # a set searched with fewer queries than kinds (live 2026-12-19: one perfume query for "بتحب الميكب
        # والبرفانات", 5 perfumes and no makeup): every kind no query names gets one, the planner's product of that
        # kind or else the kind itself
        def joined(text: str) -> str:
            return re.sub(r"[^a-z]", "", english_words(text).lower() + " " + _fold(text))

        for kind in kinds:
            words = {w.replace(" ", "") for w in re.findall(r"[a-z]{3,}(?: up)?", kind.lower())} - _KIND_FILLER
            if not words or any(w in joined(q) for w in words for q in queries) or len(queries) >= MAX_KINDS:
                continue
            queries.append(next((n for n in names if any(w in joined(n) for w in words)), kind))
            log.info("agent: kind %r had no web query: %r searched too", kind, queries[-1])
        plan["web_queries"] = queries


OWN_WORDS_MAX = 3  # a product named in a few words is searched as written; a longer message describes a need


def own_words_query(plan: dict, said: str) -> None:
    """The shopper's own words are searched as they wrote them when no web query has them: a small planner turned
    "ميكب بيز" (a makeup base / primer, in shop slang) into "مستحضرات تجميل مكياج مصر" and the answer was powders and
    palettes (live 2026-12-14). The shop slang they use is how the stores that sell it name it."""
    queries = [q for q in plan.get("web_queries") or [] if isinstance(q, str) and q.strip()]
    if not queries or set_kinds(plan):
        return
    words = _content_words(said)
    if plan.get("need_based") is True or len(words) > OWN_WORDS_MAX:
        return  # a described need ("حاجة أنضف بيها السجاد"): the planner's product name is the search, not the story
    if missing := _not_in(words, queries):
        own = re.sub(r"\s+", " ", without_budget(said)).strip()[:120]
        if own and _fold(own) not in {_fold(q) for q in queries}:
            plan["web_queries"] = [own] + queries[:MAX_WEB_QUERIES - 1]
            log.info("agent: the shopper's own words %r searched too (no web query had %s)", own, missing)


def _its_page(n: int) -> str:
    """"صفحته" for one offer, "صفحاتهم" for more ("شلت 7 عروض لما فتحت صفحته" read wrong)."""
    return "صفحته" if n == 1 else "صفحاتهم"


def _found_sold_out(n: int) -> str:
    return "لقيته خلصان لما فتحت صفحته" if n == 1 else "لقيتهم خلصانين لما فتحت صفحاتهم"


def _shopper_words(messages: list[dict]) -> str:
    """What the shopper wrote in this chat so far, oldest first: an answer to a question ("عايزها 12 فرد" after
    "غسالة اطباق بوش") is only part of the request, and searched alone it found limousine and car rental sites (live
    2026-12-19). own_words_query then searches it only when the whole is still a short product name."""
    said = [str(m.get("text") or "").strip() for m in messages if m.get("role") == "user"]
    return " ".join(t for t in said[-3:] if t)


def _content_words(text: str) -> list[str]:
    """The Arabic words of a message that say something about the product (not "عايز", "بتاع", "لو سمحت")."""
    from .query import STOPWORDS, _FOLLOW_WORDS
    skip = STOPWORDS | FILLER | _FOLLOW_WORDS | {"عايز", "عاوز", "محتاج", "عايزه", "عاوزه", "محتاجه", "ابغى", "اريد",
                                                 "بتاع", "بتاعت", "بتاعه", "بتوع", "تكون", "يكون"}
    return [w for w in re.findall(r"[^\W\d_]{3,}", _fold(without_budget(text)))
            if w not in skip and w.removeprefix("ال") not in skip and re.search(r"[\u0621-\u064a]", w)]


def _not_in(words: list[str], texts: list[str]) -> list[str]:
    """The words none of these texts has, as written, in another spelling ("تلاجه"/"ثلاجة", "برفانات"/"برفان") or
    by their Latin name ("نايكي"/"Nike")."""
    have = _fold(" ".join(texts))

    def key(w: str) -> str:
        return w.removeprefix("ال").translate(str.maketrans("ثذظ", "تدض"))[:4]
    found = re.findall(r"[\u0621-\u064a]{3,}", have)
    keys, sounds = {key(w) for w in found}, {ar_skeleton(w) for w in found}
    return [w for w in words if not (w in have or _stem(w) in have or key(w) in keys or ar_skeleton(w) in sounds
                                     or any(heard_name(t, w) for t in texts))]


MAX_KINDS = 4  # kinds of a set searched (one web query each: 2 searches per kind)


_QUESTION = re.compile(r"[?؟]|(?:^|\s)(?:ايه|إيه|ازاي|إزاي|هل|فين|امتى|إمتى|انهي|أنهي|انهى|أنهى|ليه|كام|ينفع|"
                       r"يستاهل|تنصح|تفتكر|مين|ولا ايه|what|which|how|why|is|are|does|should)(?:\s|$)", re.I)


# asks about the offers on screen without a question word: "مقارنة تفصيلية", "قارنلي بينهم", "الفرق بينهم"
_ABOUT_SHOWN = re.compile(r"مقارن|قارن|الفرق|فرق بين|بينهم|بينهما|compare|comparison|\bvs\.?\b|versus", re.I)


def _about_shown(text: str) -> bool:
    """The message asks to compare or weigh the offers on screen (a tapped suggestion often has no "?")."""
    return bool(_ABOUT_SHOWN.search(text or ""))


OLD_MODEL_ASK = "مستعمل أو كسر زيرو"
_X_MAX = re.compile(r"(?<![a-z0-9])x[\s-]?max(?![a-z0-9])", re.I)


def _lettered_name(model: tuple) -> str:
    """lettered_model's answer as it is written: "XS Max"."""
    return " ".join([model[0].upper(), *(w.title() for w in sorted(model[1]))])


def _old_iphone_used(plan: dict) -> None:
    """The iPhones named by letters (X, XS, XR, SE) are no longer made: what's sold is used, so that is searched when
    the shopper doesn't say it (live 2026-12-27: "ايفون X Max" showed only new iPhones from 58,490, while a shop
    had the XS Max at 12,150). An accessory for one, or one asked for new, stays as it is."""
    if lettered_model(english_words(str(plan.get("request") or "")).split()):  # "X Max": sold as "XS Max", nothing else
        for key in ("request", "query"):
            if isinstance(plan.get(key), str):
                plan[key] = _X_MAX.sub("XS Max", plan[key])
        plan["web_queries"] = [_X_MAX.sub("XS Max", q) if isinstance(q, str) else q for q in plan.get("web_queries") or []]
    request = str(plan.get("request") or "")
    model = lettered_model(english_words(request).split())
    if not model or _ASKS_NEW.search(request) or _is_part(request):
        return
    if not _WANTS_USED.search(_fold(request)):
        plan["request"] = request = f"{request} {OLD_MODEL_ASK}"
    # the small shops selling used ones name it in either language, and one search finds only some of them
    asks = [request, f"iPhone {_lettered_name(model)} used for sale Egypt"]
    queries = [q for q in plan.get("web_queries") or [] if isinstance(q, str) and q.strip() and q not in asks]
    plan["web_queries"] = (asks + queries)[:MAX_WEB_QUERIES]


_WANTS_TALK = re.compile(r"نصيح|نصايح|نصائح|معلومات|اشرح|شرح|الفرق|فرق بين|استفسار|سؤال|مشكل|بيعمل صوت|عطل|تصليح|صيان")


def _asks(text: str) -> bool:
    """The message is a question (a question mark or an everyday question word)."""
    return bool(_QUESTION.search(text or ""))


def _adds_words(new: str, old: str, said: str | None = None) -> bool:
    """The new request has content words the old one hasn't (folded, as words of 3+ letters). With `said` (the
    shopper's newest message), only words that message itself brought count: a tapped "مقارنة تفصيلية" whose plan
    copied earlier details into the request adds nothing (live 2026-12-19: it ran a new search instead of comparing)."""
    def words(t: str) -> set[str]:
        return {w for w in re.findall(r"[\w]{3,}", query_fold(t or "")) if not w.isdigit()}
    added = words(new) - words(old)
    if said is None:
        return bool(added)
    own = words(said)
    return any(w == s or (min(len(w), len(s)) >= 4 and (w in s or s in w)) for w in added for s in own)


def set_kinds(plan: dict) -> list[str]:
    """The different kinds of products a shopper wants together ("اكسسوارات لبدلة كحلي": tie, pocket square, belt),
    as the planner listed them: 2 or more, else [] (one kind of product is an ordinary search)."""
    kinds = list(dict.fromkeys(k.lower() for k in _strs(plan.get("kinds"), MAX_KINDS + 1, 40)))[:MAX_KINDS]
    return kinds if len(kinds) >= 2 else []


def _named_product_search(plan: dict) -> bool:
    """The planner's first reading is a search for a product the shopper named (not a need to fill, a question to
    ask or products to recommend): it needs no market check before the search."""
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    return (plan.get("action") == "search" and plan.get("need_based") is not True
            and not plan.get("suggested_products") and bool(product.get("brand") or product.get("model")
                                                            or plan.get("model_codes")))


def _db_safe(fn, *args):
    """A database read/write for a nice-to-have: if the database fails, carry on without it."""
    try:
        return fn(*args)
    except Exception as e:
        log.warning("agent: db %s failed: %s", getattr(fn, "__name__", "?"), type(e).__name__)
        return None


CHECK_PROMPT = """You plan searches for a price-comparison agent for shoppers in Egypt.
Shopper's request: {request}
Our first reading: {understood}
Planned web searches: {queries}
Planned well-known stores: {stores}
Model numbers: {codes}
Requirements: {req}

Web search results for the shopper's own words (title | snippet):
{hits}

Use these results to check what the shopper really wants before we spend searches on it: the exact product, its
product type, the variant they mean, and its official model numbers. Shoppers write slang, misspellings and mixed
Arabic/English, and the same word can mean different things for different products: read every word in the context
of this product, the way stores selling it use it. If the results clearly show the product, trust them over the first
reading; if they are unrelated or unclear, keep the first reading. Never change the product type the shopper named.
Keep every requirement of the first reading, and never add a size or amount the shopper didn't write. Model numbers only pin down ONE exact product the shopper named; when
they want a kind of product (any model that meets the specs), leave model_codes empty and keep the searches broad
enough to find every fitting model (one query per brand they want, not one example model).
If the shopper wants well-known brands, the queries must name brands
(never generic words like "ماركة مشهورة" / "brand", which find no-name shops).
Reply JSON:
{{"understood": "one short Egyptian Arabic sentence saying what you'll look for",
  "web_queries": ["2, or 3 when several brands/products are wanted: Arabic as Egyptian shoppers and stores write
                   it, and precise English with the official model number if known. Each item is ONE short search
                   in ONE language (never two searches joined with '|' or '/'); spell brand names correctly"],
  "stores": ["4-8 domains of the biggest well-known Egyptian online stores for this product (from the results
              and your knowledge)"],
  "model_codes": ["official model / part numbers of this exact variant, else []"],
  "requirements": ["hard requirements a matching product must meet, in English"],
  "changed": true if the first reading was wrong about the product or the variant}}"""
CHECK_HITS = 8
MAX_WEB_QUERIES = 3  # each one = 2 searches (well-known stores + other shops)
MARKETPLACES = ["amazon.eg", "noon.com", "jumia.com.eg"]  # sell almost everything: always in the well-known group
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


def _domains(names) -> list[str]:
    out = []
    for d in names or []:
        d = str(d).lower().strip().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
        if _DOMAIN.match(d) and trust.is_shop_candidate("https://" + d):
            out.append(d)
    return list(dict.fromkeys(out))


def _famous_sites(plan: dict) -> list[str]:
    """Well-known stores for this product: the big marketplaces + the ones the LLM named for this category.
    Falls back to our own list when the LLM named none."""
    named = _domains(plan.get("stores"))
    return list(dict.fromkeys(MARKETPLACES + named[:8])) if named else trust.FAMOUS_SITES


async def _check_plan(plan: dict, request: str) -> tuple[dict, list[dict]]:
    """One web search of the shopper's own words, then one LLM call that fixes the plan with what the web says the
    product is, so the main searches look for the right thing. The search hits are reused as store pages."""
    t = time.monotonic()
    try:
        async with httpx.AsyncClient() as client:
            hits = await websearch.search(client, request, max_results=CHECK_HITS)
    except (websearch.SearchError, httpx.HTTPError) as e:
        log.info("agent: check search failed: %s", e)
        return plan, []
    if not hits:
        return plan, []
    _progress("بتأكد من المنتج قبل ما أدور...")
    prompt = CHECK_PROMPT.format(
        request=request, understood=plan.get("understood") or request,
        queries=json.dumps(plan.get("web_queries", []), ensure_ascii=False),
        stores=json.dumps(plan.get("stores", []), ensure_ascii=False),
        codes=json.dumps(plan.get("model_codes", []), ensure_ascii=False),
        req=json.dumps(plan.get("requirements", []), ensure_ascii=False),
        hits=_hits_text(hits))
    try:
        fix = await llm.ask_json(prompt, timeout=10, budget=15, prefer="strong", step="check")
    except llm.LLMError as e:
        log.info("agent: plan check skipped: %s", e)
        return plan, hits
    queries = [q for q in fix.get("web_queries", []) if isinstance(q, str) and q.strip()][:MAX_WEB_QUERIES]
    if queries:
        plan = {**plan, "web_queries": queries}
        for k in ("model_codes", "requirements", "stores"):
            if isinstance(fix.get(k), list):
                plan[k] = [x for x in fix[k] if isinstance(x, str) and x.strip()]
        if isinstance(fix.get("understood"), str) and fix["understood"].strip():
            plan["understood"] = fix["understood"]
        if isinstance(plan.get("said"), str):  # a size the check guessed is no requirement either
            _soften_guesses(plan, plan["said"])
    TIMES["check"] = round(time.monotonic() - t, 1)
    log.info("agent: plan checked in %.1fs (changed=%s): %s", time.monotonic() - t, fix.get("changed"),
             plan.get("web_queries"))
    return plan, hits


JUDGE_PROMPT = """You are the judge of a price-comparison agent for Egypt: you get the shopper's request and a list of candidate offers
(both at the end) and decide which fit.

Return EVERY candidate that fits (often 10-25), not just the best few: the shopper wants to compare offers from
as many different stores as have it (but never add a wrong product just to have another store). Check each
candidate against EVERY requirement one by one (brand, quality, size, type, spec): if its title shows it misses
one, drop it (e.g. a no-name item when the shopper wants well-known brands).
A candidate fits when it (1) is what the shopper asked for. When the shopper described a need (e.g. "battery lasts
two days"), any product that meets the requirements fits, not only the suggested ones; judge from the title/specs
and your knowledge of that model. With a budget, a new entry-level model of the kind asked that can do the use they
named (study, office work, browsing, calls) fits: specs weaker than you'd advise are a preference it misses, said in
its note ("مناسب للوورد والتصفح، مش للبرامج التقيلة"), never a reason to drop it or to prefer used items over it. An item that must fit something (a car, a device) fits when its size class,
dimensions or compatibility fit it, even if the title doesn't name the shopper's car/device ("sure": false, the note
says what to check). Variants of one product line are DIFFERENT products
(e.g. knob/mechanical vs digital, Hero vs Hero Plus/Turbo/Lite, 50L vs 30L): drop any candidate whose title, model
number or link shows the wrong variant. Use model numbers in the title or link (e.g. 945105411 = Hero 50L mechanical)
to confirm. Store titles are often short: if nothing shows the variant either way, KEEP it with "sure": false and
say in the note what to check. Set "sure": true when the title/model/link confirms the exact variant: the brand,
type and size/capacity/spec the shopper asked for all show in it (a model number you don't know is NOT a mismatch:
judge by what the title says). A candidate you keep fits: its note never says the model/variant doesn't match (if
it doesn't, drop it); with "sure": false the note only names the detail to check on its page. And
(2) come from a legitimate retailer selling new items in Egypt. Smaller, lesser-known shops are WELCOME and often
cheaper: keep them when their trust is 35+ (real Egyptian phone, cash on delivery, return policy, warranty...).
Drop shops with trust below 30, copies/replicas, blogs, price-list / specs sites (titles like "سعر ومواصفات في مصر",
"price in Egypt <year>", links under /blog/ or /buying-guides/: they list prices but you can't buy there), classifieds and used listings (an ad by a
person selling their own item: links like /ad/ or /listing/, titles like "للبيع", "للبدل", "زي الجديد", "وارد ..."
with no shop behind it, even if the site looks organized; but when the shopper asked for a used one, such ads of the
very product they want ARE matches: keep them, the note naming its state), and prices
suspiciously far below the others for the same item. A branded item sold by a shop that isn't the brand or a big
retailer, far below what that brand charges in Egypt (common with clothes, shoes, perfume, bags), is likely a copy:
drop it, or keep it with "sure": false, "copy": true and a note saying it may not be original (same for any offer you
keep that may not be genuine: a "⚠ كوبي/تقليد" shop, a price far under the others). For beauty products: an "inspired
by" / dupe / alternative item, a tester or a body splash is not the perfume they named, another size (ml / g) is
another product, a perfume's other edition sold under the same name (Intense, Elixir, Absolu, Privé, Night, a refill)
is another product unless they named it (its concentration is not an edition: with none named, the Eau de Toilette,
Eau de Parfum and Parfum of the named perfume all fit, keep them, each is labeled for the shopper; with one named, only
that one), and a makeup item in another shade than the one they named isn't it. Check every price against what that product really costs in
Egypt today (your market knowledge + the other candidates): a price far below it (e.g. an 18 ft fridge for 2,000 EGP)
is a wrong currency, a monthly installment, a deposit or an accessory, so drop it. Used / refurbished / open-box items are never
matches unless the shopper asked for them; a shop whose signals say "بيبيع مستعمل/مجدد" sells those too: its offer is a
match only when the title or link says new (an old model sold there, e.g. a laptop of years ago, is used). But when
NO new candidate meets the request (often: a budget under what any new one costs),
the good used / refurbished ones of the kind asked for, from real shops, in the budget, ARE the shopper's real choice:
return them as alternatives (best first, the note saying "مستعمل" or "متجدد" and what to check), never an empty answer
while such offers exist.
The kind of product: when the shopper named one (a moisturizer, an air cooler), a candidate of ANOTHER kind that only
serves a similar need (a sunscreen, a plain fan) is not it: drop it, or when few candidates are the kind asked, keep
it with "other_kind": true and a note naming its kind. When the shopper described a need that different kinds of
product meet, keep the matches of one kind together in your order (best kind first), never mixed.
A sample, decant ("تقسيمة"), travel or mini size, tester, refill or a few-ml/g portion of a product normally sold in
a full size is not what a shopper asking for that product means unless they asked for a small size: keep it only
with "small": true (it goes after the full-size ones), never as the first offers. Real discounts are a plus.
An electronic device whose model is several years old and no longer made new (a laptop of an old CPU generation, an
old business line like a 2013-2018 Latitude/EliteBook/ThinkPad, a phone two or more generations back) is almost
always used or refurbished when sold today, even if its title doesn't say so: keep it only with "old": true (it goes
after the new ones, marked), and never leave out a current new model that fits in favour of such an old one. A model
still made and sold new by a big retailer (an entry Celeron / Athlon / Pentium laptop, a budget phone) is NOT old,
however weak: never "old": true for it, say what it's good for instead.
Write every Arabic text in Egyptian colloquial (عامية مصرية, not فصحى) and never guess if the shopper is a man or a
woman: no gendered address or forms about them ("كنتِ", "تبحثين", "يا باشا", "ليكي"), unless they said it. Reply JSON:
{{"matches": [{{"id": <id>, "sure": true|false, "note": "very short Egyptian Arabic note on why it fits, or what to check",
                 "kind": "what kind of product it is, in 1-3 English words (e.g. 'necktie', 'car cover')",
                 "copy": true only if it may not be genuine, "other_kind": true only if it's another kind (above),
                 "small": true only if it's a sample / decant / mini size (above),
                 "old": true only if it's an old device model likely sold used or refurbished (above)}}],
             // for a need, a gift or a set: best for THIS shopper first (fit to the need and the occasion, quality,
             // value, a trusted store), not cheapest first; otherwise any order
  "alternatives": [{{"id": <id>, "note": "...", "same_kind": true}}],  // ONLY if NO candidate meets every
             // requirement (one that does is a match, not an alternative): the closest good
             // options from legit stores that are STILL the kind of product asked for (e.g. used/refurbished from a
             // real shop, another size or brand of the same thing, another wattage / capacity, or a compatible
             // item from another maker when they asked for the original brand's: its note says plainly what differs,
             // e.g. "متوافق مع أوبو، مش أصلي من أوبو" or "45 وات مش 50"). For a named model, an alternative is a close
             // rival in its class and price range (a gaming flagship's is another gaming / flagship phone, never a
             // budget phone at a fraction of its price): none such, return []. Another kind of product is never an alternative
             // (a keychain or rust paint is not a car cover, a ring box is not a necklace): when no candidate is
             // the kind asked for, return [] and say so in the summary
  "typical_price": <what ONE genuine, new unit of the requested product usually costs in Egypt today in EGP, from
                    the big/official stores among the candidates and your own market knowledge; null when the shopper
                    described a need that many different products fit, or you really can't tell>,
  "best_deal_id": <id of the best value-for-money pick: low price + real discount + trustworthy shop, or null>,
  "summary": "1-2 Egyptian Arabic sentences: the best cheap option from a trusted store (for a need, a gift or a
              set: the pick that suits this shopper best and why, not just the cheapest) and any useful advice
              (name stores and prices, never the candidate ids; if the cheapest offer looks too cheap to be genuine,
              say so; never guess the shopper is a man or a woman: no "يا باشا"/"يا هانم", no gendered forms about
              them unless they said it themselves)",
  "suggestions": ["0-4 short Egyptian Arabic next messages the shopper may want to tap after seeing these results,
                   written as the shopper would say them, e.g. 'إيه الفرق بين أول اتنين؟', 'فيه لون تاني؟', 'سامسونج
                   بس'. Only what we can do (below)"]}}
{can_do}

The request and the candidates to judge (reply with the JSON above):
Shopper request: {raw}
Requirements: {req}
{options}Preferences (read from the shopper's vague words, NOT requirements: put candidates that meet them first, but a
candidate that meets every requirement is a match even when it misses a preference, never dropped or made an
alternative for it): {prefs}
Model numbers of the requested product (from the planner, may be incomplete): {codes}
Products the planner thinks fit the shopper's need (examples, NOT a complete list): {suggested}
{kinds}Avoid: {avoid}
Budget (EGP): min {minp}, max {maxp} (every candidate is inside it already; for a need or a gift, things worth
about the budget fit better than the cheapest trinkets)
{known}Candidates (id, store, store trust 0-100 with the signals found on its site, condition if not new,
price EGP, discount, title, product link path (often holds the model number):
{items}
"""


PAGE_READ_PROMPT = """This is the text of a web page found while searching Egyptian online stores (links shown as
[link: url] or markdown [text](url)). Extract the products for sale on it that could fit this shopper's request (any
brand or model that may fit, not only the one in the search words; a later step judges the exact match;
the request is given below the format).
Reply JSON: {{"page": "shop" (a store's product or listing page, where you can buy) or "article" (news, blog, review,
guide, price list or specs page: it only talks about products),
"currency": "currency of the prices on the page, e.g. EGP, USD, SAR",
"products": [{{"title": "...", "price": number (current price as shown, no old price),
"old_price": number or null (the crossed-out price before the discount, only if the page shows one),
"url": "the product link from the text or null", "condition": "new" | "used" | "refurbished",
"in_stock": true | false | null (false if the page shows out of stock / sold out / غير متوفر / نفذت الكمية)}}]}}
At most 12 products. Use only prices written on the page; never guess. Empty list if none, if the page is an
article, or if the prices are monthly installments.
REQUEST: {query}
PAGE:
{text}"""
MAX_READER_PAGES = 8  # failed pages retried through a reader service per search
MAX_LLM_PAGES = 6  # pages with no structured data that the LLM reads itself (free-tier friendly)
MIN_CRAWLED_TEXT = 800  # shorter "page text" from the search service is just a snippet
MIN_TRUST = 30  # unknown shops below this (few real-shop signals on their site) are never shown
MAX_LLM_READS = 8  # all LLM page reads per search, incl. pages the reader service opened
PER_STORE_READS = 2  # LLM reads per store, so more stores get read (a third listing page of one store mostly repeats)
LLM_READ_PARALLEL = 3  # pages read at once; each goes to a different model first, so per-minute limits hold
PAGE_TIMEOUT = 7         # one store page: slower than this = a slow site, the reader service tries it instead
PATIENT_PAGE_TIMEOUT = 15  # the same in a background check (today's deals list)
KNOWN_PAGE_TIMEOUT = 13  # a well-known store's page (Amazon's are ~2 MB, Jumia answers our crawler in 3-10 s)
PAGES_DEADLINE = 9       # all store pages: stop waiting for stragglers after this
RETRY_PAGES = 6          # smaller shops' pages that timed out among all the others: opened once more, alone
RETRY_DEADLINE = 8       # ... within this (side by side with the reader service)
KNOWN_PAGES_EXTRA = 5    # ... except a well-known store's pages, which get this much longer (Amazon, Jumia, B.TECH:
                         # their offers matter most, and their big pages are the slowest to read on the free server)
READING_DEADLINE = 20    # LLM reading of pages without product data (incl. the reader service)
READER_DEADLINE = 12     # the reader service (Tavily Extract / Jina) for pages we couldn't open
READER_ENOUGH = 15       # ... unless the pages that opened gave this many offers already: then
READER_SHORT = 6         # ... this much


async def _within(seconds: float, coros: list, more: tuple[float, list[bool]] | None = None) -> list:
    """Run all, wait at most `seconds`; anything not done by then counts as a TimeoutError result.
    `more`: (extra seconds, which ones): those still running at the deadline get that much longer, the others don't."""
    tasks = [fetchers._owned(asyncio.ensure_future(c)) for c in coros]
    if not more or not tasks:
        return await _results(seconds, tasks)
    extra, which = more
    t0 = time.monotonic()
    await asyncio.wait(tasks, timeout=seconds)
    late = [t for t, w in zip(tasks, which) if w and not t.done()]
    for t, w in zip(tasks, which):
        if not w and not t.done():
            t.cancel()
    if late:
        await asyncio.wait(late, timeout=max(0.0, seconds + extra - (time.monotonic() - t0)))
    return await _results(0, tasks)


async def _results(seconds: float, tasks: list) -> list:
    if not tasks:
        return []
    done, pending = await asyncio.wait(tasks, timeout=seconds)
    for task in pending:
        task.cancel()
    out = []
    for task in tasks:
        if task in pending or task.cancelled():
            out.append(TimeoutError("slow"))
        else:
            out.append(task.exception() or task.result())
    return out


# Live progress for the page ("found 40 products, comparing..."): main.py sets a callback for the request.
PROGRESS: contextvars.ContextVar = contextvars.ContextVar("progress", default=None)


def _progress(text: str) -> None:
    if (say := PROGRESS.get()) is not None:
        say(text)


# First results while the search goes on (the big stores' offers from our own price list, already checked on their
# pages): main.py sets a callback that sends them to the page.
PARTIAL: contextvars.ContextVar = contextvars.ContextVar("partial", default=None)


# the checked price pages in the budget (budget_shelf) already on screen: a later preview with fewer offers keeps them
SHELF_SHOWN: contextvars.ContextVar = contextvars.ContextVar("shelf_shown", default=None)


# how many checked offers the shopper's screen shows now (this search's previews): a preview that grows the list
# replaces it, one with fewer offers doesn't (an offer seen mustn't vanish while the search goes on)
SCREEN: contextvars.ContextVar = contextvars.ContextVar("screen", default=None)


def _partial(data: dict, grow: bool = False) -> bool:
    """Sends a preview of the answer to the page. `grow`: only when it shows more offers than the screen does now.
    True when sent."""
    if (steer := STEER.get()) is not None and steer.waiting():
        return False  # the shopper added to the request: these offers were picked for the old one (the answer re-checks them)
    shelf = SHELF_SHOWN.get()
    if shelf and len(data.get("results") or []) < MIN_RESULTS:
        have = {r.get("url") for r in data.get("results") or []}
        data = {**data, "results": list(data.get("results") or []) + [r for r in shelf if r["url"] not in have]}
        data["count"] = len(data["results"])
    seen = SHOWN.get()
    screen = SCREEN.get()
    n = len([r for r in data.get("results") or [] if not (seen and seen.unfit(r.get("title") or ""))])
    if grow and screen is not None and n <= screen["n"]:
        return False  # (not shown: not in the ledger of shown offers either)
    if seen is not None:
        data = seen.note(data)
    data = match_cards(data)  # (after the offers above were added or left out: the text is about these)
    if screen is not None:
        screen["n"] = n
    if (show := PARTIAL.get()) is not None:
        show(data)
    return True


def _preview(offers: list[Product], plan: dict, raw: str, options: str, note: str, grow: bool = True) -> bool:
    """Checked offers shown while the search goes on, in the order and mix the answer uses."""
    # each offer streams in as its page confirms it, before the answer's own budget check: the budget holds here
    # too (live 2026-12-19: cheap offers far under "من الف لالفين" flashed on screen before the answer)
    offers = _keep_budget(list(offers), _amount(plan.get("min_price")), _amount(plan.get("max_price")))[0]
    # another model than the one named ("Infinix Hot 70" for "Infinix NOTE 60 Pro") waits for the answer: only it
    # knows whether the model itself was found (live 2026-12-20: a shopper's first screen was four cheaper Infinix
    # models from one shop, the Note 60 Pro offers still being checked, and they wrote "you are getting results for
    # different models")
    firsts = _shown_varied(_ordered([p for p in _label_other_models(offers, raw) if not p.other_model], options), plan)
    if not firsts:
        return False
    return _partial({"results": [p.to_dict() for p in firsts], "count": len(firsts),
                     "request": plan.get("request") or raw, "understood": plan.get("understood", ""),
                     "summary": _honest_summary("", firsts, pending=True), "note": note}, grow=grow)


class Shown:
    """The offers this search already put on the shopper's screen (each checked on its own page just before), and
    what was proven wrong about any of them since: its page now says sold out / without the asked size, or the judge
    read it and turned it down. The answer keeps every shown offer that wasn't proven wrong: an offer that appears
    and then vanishes is worse than one never shown (live 2026-12-02: a fridge shown, then "0 مناسب"; earbuds at
    832 and 999 shown, then an answer without them)."""

    def __init__(self, wanted: str = "", kinds: set[str] | None = None, parts_ok: bool = True,
                 best_from: float | None = None):
        self.best_from = best_from       # _best_class: from this price a judge's no doesn't take a phone out
        self.kinds = set(kinds or ())    # the kinds of product the shopper named ("laptop"): a preview never shows
        # another kind, or (parts_ok False) an accessory or a piece of furniture for it, whatever let it through
        # (our index's attributes, a page's words): live 2026-12-04 a folding laptop table at 197 EGP was shown as
        # the cheapest checked "laptop" under 20,000
        self.parts_ok = parts_ok
        self.offers: dict[str, dict] = {}  # page id -> the offer as shown
        self.gone: set[str] = set()       # its page, opened again, says sold out or without the shopper's option
        self.refused: set[str] = set()    # the judge read it for this request and said it isn't what was asked
        self.named: set[str] = set()      # offers whose title is the very model the shopper wrote (instant_offers): a
        # judge's no alone doesn't take one out (live 2026-12-24: a Galaxy A56 at 23,500 on screen in a second, then
        # an answer whose cheapest was 31,000)
        self.wanted = wanted              # the request's words (english_words): a title that says it lacks one is
        # never shown ("Defrost" for "نو فروست")

    def note(self, data: dict) -> dict:
        results = [r for r in data.get("results") or [] if not self.unfit(r.get("title") or "")]
        if len(results) != len(data.get("results") or []):
            data = {**data, "results": results, "count": len(results)}
        for r in results:
            if r.get("url") and isinstance(r.get("price"), (int, float)):
                # (the latest showing wins: a price page shown before the judge read it comes back with the judge's
                # note and marks, live 2026-12-19: an old Dell Latitude kept as first shown, unmarked, first again)
                self.offers[_page_id(r["url"]) or r["url"]] = dict(r)
        return data

    def mark(self, picks: list[Product]) -> None:
        """The judge's word on offers already shown before it read them (its note, a used / old mark, an
        alternative): kept on their shown copy, which is what comes back when their page can't be checked now
        (live 2026-12-19: an old Dell Latitude shown first from our price pages, unmarked again in the answer)."""
        for p in picks:
            if (r := self.offers.get(_vid(p))) is not None:
                r.update({k: getattr(p, k) for k in ("note", "condition", "unconfirmed", "alternative", "variant",
                                                     "best_deal") if getattr(p, k) is not None})

    def contradicts(self, title: str) -> bool:
        """The title says it lacks what was asked, or that it's made only for the other one of women and men (live
        2026-12-09: men's jackets shown first for "جاكيت شتوي حريمي", then gone from the answer)."""
        return bool(self.wanted) and (lacks_wanted(title, self.wanted) or other_gender(title, self.wanted))

    def unfit(self, title: str) -> bool:
        """Never on the screen before a judge has read it: it says it lacks what was asked, names only another kind
        of product than the one asked for, or is an accessory of it."""
        return (self.contradicts(title) or not same_kind(title, self.kinds)
                or not self.parts_ok and is_accessory(title))

    def keep(self, picks: list[Product], minp=None, maxp=None) -> list[Product]:
        """The shown offers the answer left out, unless proven wrong since (or out of the budget, or the title says
        it lacks what was asked): added back as they were shown."""
        have = {_vid(p) for p in picks}
        out = []
        for vid, r in self.offers.items():
            if vid in have or vid in self.gone or vid in self.refused or self.unfit(r.get("title") or "") \
                    or r.get("alternative") and r.get("variant") in SUBTYPE_LABELS \
                    or ruled_out_kind(r.get("variant"), self.wanted) \
                    or ruled_out_kind(subtype_of(r.get("title") or ""), SHOPPER_SAID.get()):  # (_label_other_models drops those)
                continue
            p = Product(**{f.name: r[f.name] for f in fields(Product) if f.name in r})
            if (maxp is None or _paid(p) <= maxp) and (minp is None or _paid(p) >= minp):
                out.append(p)
        return out

    def in_class(self, p: Product) -> bool:
        return (self.best_from is not None and _paid(p) >= self.best_from and p.trusted and not _doubtful(p)
                and not p.condition and bool(device_model(p.title)) and not is_accessory(p.title)
                and not self.unfit(p.title))

    def note_named(self, results: list[dict]) -> None:
        """The shelf's early offers of the model the shopper wrote, on the screen already."""
        self.named.update(_page_id(r["url"]) or r["url"] for r in results)
        self.note({"results": results})

    def is_named(self, p: Product) -> bool:
        return _vid(p) in self.named and not _doubtful(p) and not p.condition and not self.unfit(p.title)

    def was_shown(self, p: Product) -> bool:
        return _vid(p) in self.offers

    def changed(self, wanted: str, kinds: set[str] | None = None, parts_ok: bool = True,
                best_from: float | None = None) -> None:
        """The shopper changed the request while it ran: what was shown was for the old one."""
        self.offers.clear()
        self.refused.clear()
        self.named.clear()
        self.wanted, self.best_from = wanted, best_from
        self.kinds, self.parts_ok = set(kinds or ()), parts_ok


def _kind_gate(plan: dict, raw: str) -> dict:
    """What every offer shown before a judge read it must be (Shown.unfit): the kinds of product the request names,
    and whether accessories are what the shopper wants. A set of kinds (a suit's accessories, a gift) is the judge's
    to read: no gate."""
    if set_kinds(plan):
        return {"kinds": set(), "parts_ok": True}
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    eng = english_words(_without_budget(" ".join([raw, str(plan.get("request") or "")])))
    kinds = kinds_in(eng) or kinds_in(str(product.get("kind") or ""))
    said = _fold(_without_budget(" ".join([raw, str(plan.get("request") or "")])))  # "ترابيزة لابتوب": Arabic
    # accessory words english_words doesn't know
    return {"kinds": kinds, "parts_ok": wants_accessory(eng) or wants_accessory(said)
            or wants_accessory(str(product.get("kind") or "").lower())}


def _wanted_words(plan: dict, raw: str) -> str:
    """The request with its requirements in the English words titles use (for Shown.contradicts)."""
    reqs = [r for r in plan.get("requirements") or [] if isinstance(r, str)]
    return english_words(" ".join([raw, str(plan.get("request") or ""), *reqs]))


SHOWN: contextvars.ContextVar = contextvars.ContextVar("shown", default=None)
# the features the shopper asked for (query.FEATURES: "no frost", "inverter"...): an offer the judge kept unsure
# because its title doesn't say one is confirmed when its page's own description does (_feature_on_page)
FEATURES_WANTED: contextvars.ContextVar = contextvars.ContextVar("features_wanted", default=())
# Every offer title this search looked at (any store), so a kind one store's title names carries over to the same
# product in another store whose title doesn't (query.kind_from_twin)
SEEN_TITLES: contextvars.ContextVar = contextvars.ContextVar("seen_titles", default=None)
# The shopper's own messages for this search: the planner's request may leave out what they ruled out ("فوق
# أوتوماتيك" planned as "washing machines 7 kg", live 2026-12-19, with half-automatic ones as one of its kinds)
SHOPPER_SAID: contextvars.ContextVar = contextvars.ContextVar("shopper_said", default="")


def _note_gone(products) -> None:
    if (seen := SHOWN.get()) is not None:
        seen.gone.update(_vid(p) for p in products)


def _note_refused(products) -> None:
    if (seen := SHOWN.get()) is not None:
        seen.refused.update(_vid(p) for p in products if not seen.in_class(p) and not seen.is_named(p))


_ASK_WORDS = {"رشحلي", "رشح", "قولي", "هاتلي", "هات", "السوق", "ذكي", "اشتري", "phone", "smartphone", "smart", "mobile",
              "buy", "get", "can", "what", "which", "is", "me", "recommend", "between", "from", "to", "بين", "و", "انهي", "ايه"}


def _best_class(plan: dict, raw: str) -> float | None:
    """For "أحسن موبايل من 20 لـ 40 ألف" with no other condition, the price from which any phone of a known store is a
    choice to compare: the judge names a few and leaves out as good ones (live 2026-12-23: a Xiaomi 17T and a Galaxy
    A57 "refused" once and first the time before), and the comparison, which sees their specs, orders them. None for
    any other request: with a brand, a feature or a word we don't know, the judge's no is a no."""
    maxp = plan.get("max_price")
    if not plan.get("wants_best") or not isinstance(maxp, (int, float)) or plan.get("pick_options") \
            or not _is_device_request(plan, raw):
        return None
    from .query import STOPWORDS
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    if any(str(want.get(k) or "").strip() for k in ("brand", "model", "size")):
        return None
    known = {_fold(w) for w in STOPWORDS | _ASK_WORDS | _SEARCH_NOISE | FILLER}
    for text in {raw or "", str(plan.get("request") or raw or "")}:
        for w in re.findall(r"[^\W_]+", _without_budget(text).lower()):
            if not (w.isdigit() or _fold(w) in known or describes(w) or wants_best(w) or kinds_in(english_words(w))):
                return None
    return WORTH_SHARE * maxp


class Steer:
    """What the shopper adds to a search while it runs ("11 و 13 كيلو" after "غسالة توشيبا فوق اوتوماتيك"): the
    planner reads the addition with the chat (main: /api/chat/steer) and its new plan waits here; the running search
    takes it at its next step (run: before searching, before judging, before answering), so the offers found so far
    are judged again against it instead of starting a new search (no web search or page read is repeated)."""

    def __init__(self, client: str | None = None):
        self.client = client
        self.request = ""          # the running search's request, the planner's "current request" for an addition
        self.product: dict | None = None  # ... and its product (an addition naming another product is a new turn)
        self.plan: dict | None = None
        self.texts: list[str] = []  # the shopper's additions, oldest first
        self.version = 0            # additions planned
        self.applied = 0            # ... and taken by the search
        self.planning = 0           # additions the planner is still reading
        self.closed = False         # the search answered: an addition now is a new turn
        self.changed = asyncio.Event()
        # the turn is understood: `request` is its own, not the turn before's (main sets it False while it plans)
        self.planned = True
        self.notify = None          # (event) -> sent to the page

    def waiting(self) -> bool:
        return self.version > self.applied

    def add(self, text: str, plan: dict) -> None:
        self.texts.append(text)
        self.plan = plan
        self.version += 1
        self.changed.set()

    def take(self) -> dict | None:
        if not self.waiting():
            return None
        self.applied = self.version
        return self.plan


STEER: contextvars.ContextVar = contextvars.ContextVar("steer", default=None)
# the plan fields an addition changes; the search fields only while nothing was searched yet
STEER_FIELDS = ("request", "understood", "requirements", "pick_options", "product", "avoid", "max_price", "min_price",
                "budget_kind", "budget_ok", "budget_cleared", "model_codes", "need_based", "suggested_products",
                "need_specs", "kinds", "preferences")
STEER_SEARCH_FIELDS = ("web_queries", "queries", "stores", "shopper_stores")
STEER_WAIT = 12  # seconds the answer waits for an addition the planner is still reading


def _take_steer(plan: dict, searched: bool) -> dict | None:
    """The running search's plan with the shopper's newest addition, or None when there is none."""
    steer = STEER.get()
    new = steer.take() if steer is not None else None
    if not new:
        return None
    keys = STEER_FIELDS + (() if searched else STEER_SEARCH_FIELDS)
    merged = {**plan, **{k: new[k] for k in keys if k in new}, "checked": True}  # (the product was checked already)
    merged["steered"] = list(steer.texts)
    steer.request = merged.get("request") or steer.request
    steer.product = merged.get("product") or steer.product
    log.info("agent: the shopper added %r: request now %r", steer.texts[-1], merged.get("request"))
    _progress("ضفت كلامك للطلب، وبراجع العروض عليه...")
    return merged


async def _steer_soon() -> None:
    """Before answering: an addition the planner is still reading gets a few seconds to arrive."""
    steer = STEER.get()
    if steer is None or not steer.planning:
        return
    steer.changed.clear()
    try:
        await asyncio.wait_for(steer.changed.wait(), STEER_WAIT)
    except asyncio.TimeoutError:
        pass


def same_product(old: dict | None, new: dict | None) -> bool:
    """An addition refines the running search (same kind of product, `product` of two plans) rather than asking for
    another product."""
    kind = lambda p: str(p.get("kind") or "").lower().strip() if isinstance(p, dict) else ""
    a, b = kind(old), kind(new)
    if not a or not b or a == b:
        return True
    wa, wb = set(re.findall(r"[a-z]+", a)), set(re.findall(r"[a-z]+", b))
    return bool(wa & wb) and (wa <= wb or wb <= wa)


_TIMES: contextvars.ContextVar = contextvars.ContextVar("times", default=None)


class _Times:
    """Seconds per stage of this search (log, /admin and the live check). One dict per shopper's request: searches
    running at the same time used to share one, and one search clearing it made another fail with KeyError 'search'
    (live 2026-11-26, a 500 for "ريلمي 12 برو بلس"). new_search() starts a request's own; tasks it starts share it."""

    def _d(self) -> dict:
        d = _TIMES.get()
        if d is None:
            d = {}
            _TIMES.set(d)
        return d

    def __getitem__(self, k):
        return self._d().get(k, 0.0)

    def __setitem__(self, k, v):
        self._d()[k] = v
        _mark(k)

    def __iter__(self):
        return iter(self._d())

    def __len__(self):
        return len(self._d())

    def get(self, k, default=None):
        return self._d().get(k, default)

    def keys(self):
        return self._d().keys()

    def items(self):
        return self._d().items()

    def clear(self):
        self._d().clear()

    def update(self, *a, **kw):
        self._d().update(*a, **kw)


TIMES = _Times()


def cpu_clock() -> dict:
    """The server's CPU so far: this process's own CPU seconds, and (Linux containers) the whole container's CPU use
    and the time its CPU quota froze it. Render's free plan gives a tenth of a CPU: a search whose steps wait for the
    CPU, not for stores or models, shows it as frozen time (the live check prints it per step)."""
    out = {"wall": time.monotonic(), "cpu": time.process_time(), "other": (_OTHER_WORK.get("other") or [0.0])[0]}
    try:  # the event loop's own thread (network, TLS, JSON, everything not sent to a worker thread)
        with open(f"/proc/self/task/{_LOOP_TID}/stat") as f:
            ticks = f.read().rsplit(")", 1)[1].split()
        out["loop"] = (int(ticks[11]) + int(ticks[12])) / _TICKS
    except (OSError, IndexError, ValueError):
        pass
    for path, use, frozen, scale in (("/sys/fs/cgroup/cpu.stat", "usage_usec", "throttled_usec", 1e6),
                                     ("/sys/fs/cgroup/cpu,cpuacct/cpu.stat", "", "throttled_time", 1e9),
                                     ("/sys/fs/cgroup/cpu/cpu.stat", "", "throttled_time", 1e9)):
        try:
            with open(path) as f:
                rows = dict(row.split() for row in f if len(row.split()) == 2)
        except (OSError, ValueError):
            continue
        if use and use in rows:
            out["box_cpu"] = int(rows[use]) / scale
        if frozen in rows:
            out["frozen"] = int(rows[frozen]) / scale
        break
    return out


_LOOP_TID = threading.main_thread().native_id  # (uvicorn runs the event loop in the main thread)
try:
    _TICKS = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):
    _TICKS = 100
_CLOCK: contextvars.ContextVar = contextvars.ContextVar("clock", default=None)
# CPU seconds of this request's work in worker threads, by function (and store, for a page): where the free server's
# tenth of a CPU goes. The rest of the request's CPU is the event loop's own (network, TLS, JSON).
_WORK: contextvars.ContextVar = contextvars.ContextVar("work", default=None)


def _work_key(fn, args) -> str:
    name = getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None) or type(fn).__name__
    url = next((a for a in args[:2] if isinstance(a, str) and a.startswith("http")), "")
    return f"{name} {trust.domain(url)}" if url else name


def _timed(fn, args: tuple, kwargs: dict):
    """`fn` measured in the thread that runs it (its own CPU, not the wait for the CPU): counted in the request that
    asked for it, even when that request stopped waiting (its CPU was spent all the same)."""
    rec = _WORK.get()
    if rec is None:  # work outside a shopper's request (cron jobs, the server's own clock): counted all together
        rec, key = _OTHER_WORK, "other"
    else:
        key = _work_key(fn, args)

    def run():
        t = time.thread_time()
        try:
            return fn(*args, **kwargs)
        finally:
            got = rec.setdefault(key, [0.0, 0])
            got[0] += time.thread_time() - t
            got[1] += 1
    return run


_OTHER_WORK: dict = {}  # worker-thread CPU of work outside shoppers' requests (cpu_clock()'s "other")
_TO_THREAD = asyncio.to_thread


async def _to_thread_timed(func, /, *args, **kwargs):
    await llm.shopper_first()  # background work waits while a shopper's search runs (the CPU is theirs)
    return await _TO_THREAD(_timed(func, args, kwargs))


asyncio.to_thread = _to_thread_timed  # every module's asyncio.to_thread (they all run a request's CPU work)


def work_cpu(top: int = 12) -> dict:
    """This request's worker-thread CPU by function: {name: [cpu s, calls]}, the biggest first."""
    rec = _WORK.get() or {}
    items = sorted(((k, [round(v[0], 2), v[1]]) for k, v in list(rec.items())), key=lambda kv: -kv[1][0])
    out = dict(items[:top])
    if len(items) > top:
        out["(others)"] = [round(sum(v[0] for _, v in items[top:]), 2), sum(v[1] for _, v in items[top:])]
    out["(all threads)"] = [round(sum(v[0] for _, v in items), 2), sum(v[1] for _, v in items)]
    return out
_MARKS: contextvars.ContextVar = contextvars.ContextVar("marks", default=None)


def _mark(step: str) -> None:
    """When a step ended (seconds since the request started) and the CPU used by then: TIMES only says how long each
    step took, not when, nor whether it waited for the CPU."""
    start, marks = _CLOCK.get(), _MARKS.get()
    if start is None or marks is None:
        return
    now = cpu_clock()
    marks[step] = {k: round(now[k] - start[k], 1) for k in now if k in start}


def timeline() -> dict:
    """{step: {"wall": s since the request started, "cpu": this process's CPU s by then, "box_cpu"/"frozen": the
    container's}} plus "total" (now)."""
    out = dict(_MARKS.get() or {})
    if (start := _CLOCK.get()) is not None:
        now = cpu_clock()
        out["total"] = {k: round(now[k] - start[k], 1) for k in now if k in start}
    return out


def new_search() -> None:
    """A shopper's request starts: its own stage times, not another request's."""
    _TIMES.set({})
    _CLOCK.set(cpu_clock())
    _MARKS.set({})
    _WORK.set({})
    _LLM_PAGES.set([])
    _PAGE_READS.set([0, 0])
    _VERIFY_ROUNDS.set([])
    _JUDGE_SHADOW.set([])
    _FUNNEL.set({})


# each store's way through one search (the live check shows it): how many of its pages the web search found, how many
# were opened, its offers, what the judge kept, what its pages confirmed, what was shown. Shows where a store drops out
_FUNNEL: contextvars.ContextVar[dict | None] = contextvars.ContextVar("funnel", default=None)
FUNNEL_STAGES = ("found", "cut", "opened", "offers", "fit", "checked", "shown")


def _funnel(stage: str, urls) -> None:
    f = _FUNNEL.get()
    if f is None:
        return
    for u in urls:
        if u:
            row = f.setdefault(trust.domain(u), {})
            row[stage] = row.get(stage, 0) + 1


JUDGED_OUT_SHOWN = 20  # offers the judge left out, kept for the live check


def store_funnel() -> dict:
    """{store: {stage: count}}, the stores with an offer first, most shown first."""
    f = _FUNNEL.get() or {}
    return dict(sorted(f.items(), key=lambda kv: (-kv[1].get("shown", 0), -kv[1].get("offers", 0),
                                                   -kv[1].get("found", 0))))


# each LLM judge call of this search, with the small learned judge beside it (app/judgemodel.py): how often they agreed
_JUDGE_SHADOW: contextvars.ContextVar[list | None] = contextvars.ContextVar("judge_shadow", default=None)


def judge_shadow() -> list[dict]:
    return list(_JUDGE_SHADOW.get() or [])


SMALL_CUT_LEAVES = 4  # the small judge leaves candidates out of the LLM judge's list only when this many stay in it


def _small_judge_cut(fresh: list[Product], plan: dict, raw: str, codes: list[str]) -> list[Product]:
    """The candidates the small learned judge (app/judgemodel.py) is sure don't fit: they aren't sent to the LLM judge,
    which then reads a shorter list (fewer tokens). Only below its trained cut, where on requests it never saw it
    almost never dropped an offer the LLM kept; never when that would leave the LLM fewer than SMALL_CUT_LEAVES to
    judge (it also picks close alternatives when nothing fits). The live check shows how many were left out."""
    try:
        cands = [judgemodel.cand_of(p, _slug(p.url), _paid(p)) for p in fresh]
        ctx = judgemodel.context(raw, plan, codes, [c["price"] for c in cands])
        cut = [p for p, c in zip(fresh, cands) if judgemodel.cut_no(judgemodel.facts(c, ctx))]
    except Exception as e:  # (the small judge never breaks a search)
        log.info("agent: small judge: %s: %s", type(e).__name__, e)
        return []
    if not cut or len(fresh) - len(cut) < SMALL_CUT_LEAVES:
        return []
    log.info("agent: the small judge left out %d of %d candidates", len(cut), len(fresh))
    if (rows := _JUDGE_SHADOW.get()) is not None and len(rows) < 6:
        rows.append({"n": len(fresh), "cut": len(cut), "agree": 0, "sure": 0, "sure_agree": 0, "sure_no_but_fit": 0})
    return cut


def _slug_adds(p: Product) -> bool:
    """The offer's link says something its title doesn't (a model code, a size, the product's name in English for an
    Arabic title): then the judge reads it. A link that only repeats the title's words is left out of the judge's list
    (fewer tokens, nothing lost)."""
    slug = _slug(p.url)
    if not slug:
        return False
    words = {w for w in re.split(r"[^a-z0-9\u0600-\u06ff]+", unquote(slug).lower()) if len(w) > 1 and not w.isdigit()
             or w.isdigit() and len(w) >= 2}
    have = set(re.split(r"[^a-z0-9\u0600-\u06ff]+", _UNIT_GLUE.sub(r"\1\2", (p.title or "").lower())))
    have |= set(re.split(r"[^a-z0-9\u0600-\u06ff]+", (p.title or "").lower()))
    return bool(words - have - _SLUG_NOISE)


_UNIT_GLUE = re.compile(r"(\d)\s+(gb|tb|kg|ml|inch|hp)\b")
_SLUG_NOISE = {"html", "htm", "php", "aspx", "en", "ar", "eg", "egypt", "product", "products", "p", "dp", "item", "buy",
               "with", "and", "for", "the", "of", "in", "by", "ref"}


def _judge_lesson(fresh: list[Product], fits: dict, plan: dict, raw: str, codes: list[str], model: str) -> dict | None:
    """The LLM judge's verdicts on these candidates: saved as lessons for the small judge, which judges beside it."""
    cands = [judgemodel.cand_of(p, _slug(p.url), _paid(p)) for p in fresh]
    ctx = judgemodel.context(raw, plan, codes, [c["price"] for c in cands])
    kept = [id(p) in fits for p in fresh]
    stats = judgemodel.shadow(cands, ctx, kept)
    judgemodel.remember(cands, ctx, kept, [id(p) in fits and not p.unconfirmed for p in fresh], model)
    return stats


# each results check of this search (_verify_stock): how many result pages it had, opened, checked, skipped when its
# time was up, sent to the reader and to an LLM read, and confirmed: the live check prints it
_VERIFY_ROUNDS: contextvars.ContextVar[list | None] = contextvars.ContextVar("verify_rounds", default=None)


def verify_rounds() -> list[dict]:
    return list(_VERIFY_ROUNDS.get() or [])


# the store pages the LLM read for this search ("domain listing" / "domain product"), shown by the live check, so
# the pages that still cost an LLM call can be found and read without one
_LLM_PAGES: contextvars.ContextVar[list | None] = contextvars.ContextVar("llm_pages", default=None)


def llm_pages() -> list[str]:
    return list(_LLM_PAGES.get() or [])


# store pages read for this search: [read with no LLM call, read by the LLM]
_PAGE_READS: contextvars.ContextVar[list | None] = contextvars.ContextVar("page_reads", default=None)


def _count_read(by_llm: bool, label: str = "") -> None:
    if (reads := _PAGE_READS.get()) is not None:
        reads[1 if by_llm else 0] += 1
    if label and (pages := _LLM_PAGES.get()) is not None and len(pages) < 40:
        pages.append(label)


def page_reads() -> dict:
    """How this search's store pages were read: {"without_llm": n, "llm": m}."""
    reads = _PAGE_READS.get() or [0, 0]
    return {"without_llm": reads[0], "llm": reads[1]}


PAGE_CHARS = 3000  # page text sent to the LLM: the part with the products (most of a page is menus and footers)
_PRICE_NUM = re.compile(r"\d[\d,.]{2,}")


def _page_text(html: str, focus: list[str], limit: int = PAGE_CHARS, base_url: str = "", top: bool = False) -> str:
    """Readable page text with links kept, cut to the window that mentions the product most (search words and
    prices), so the LLM reads less text without losing the products."""
    html = drop_blocks(html, ("script", "style", "noscript", "svg", "head"))
    html = re.sub(r"<a\b[^<>]*href=[\"']([^\"'#?<>]+)[^\"'<>]*[\"'][^<>]*>(.{0,3000}?)</a>", r" \2 [link: \1] ", html,
                  flags=re.S | re.I)
    text = strip_tags(html)
    text = extract_mod._MD_IMAGE.sub(" ", text)  # markdown images (reader services): no names or prices
    text = re.sub(r"\]\((https?://[^)\s?#]++)[^)\s]*+\)", r"](\1)", text)  # tracking parameters on markdown links
    if base_url and (site := urlparse(base_url).netloc):  # this site's own links as paths (urljoin restores them)
        text = re.sub(r"https?://" + re.escape(site) + r"(?=/)", "", text)
    text = re.sub(r"\[link: (?:javascript:|mailto:|tel:)[^\]]*\]", " ", text)
    seen: set[str] = set()

    def once(m: re.Match) -> str:  # a product card repeats its link 3-5 times (image, title, rating, price...)
        if m.group(1) in seen:
            return " "
        seen.add(m.group(1))
        return m.group(0)
    text = re.sub(r"\[link: ([^\]]+)\]", once, text)
    text = re.sub(r"\s+", " ", unescape(text))
    if len(text) <= limit:
        return text
    low = text.lower()
    marks = sorted(m.start() for w in {w.lower() for w in focus if len(w) > 2} for m in re.finditer(re.escape(w), low))
    if not marks:
        return text[:limit]
    prices = [m.start() for m in _PRICE_NUM.finditer(text)]

    def score(start: int) -> int:  # search words + prices inside the window
        end = start + limit
        return sum(start <= i < end for i in marks) + sum(start <= i < end for i in prices) // 2
    # top: from where the product is first named (a product page's own title and buy box come before the
    # related items, which can name the same words more often)
    start = max(0, marks[0] - 300) if top else max((max(0, i - 300) for i in marks[::max(1, len(marks) // 40)]), key=score)
    return text[start:start + limit]


async def _llm_read_page(url: str, html: str, query: str, spread: int = 0, focus: str = "") -> list[Product]:
    """`query` says what the shopper wants; `focus` (default: the query) holds the words used to find the part
    of a long page that shows the product."""
    words = [w for w in re.split(r"\W+", focus or query) if len(w) > 2]
    text = await asyncio.to_thread(_page_text, html, words, PAGE_CHARS, url)  # CPU work: off the event loop
    data = await llm.ask_json(PAGE_READ_PROMPT.format(query=query, text=text),
                              prefer="bulk", spread=spread, step="read_page")
    if data.get("page") == "article":
        raise NotAStore("article page (not a store)")
    cur = str(data.get("currency") or "").strip()
    if cur and cur.upper() not in {c.upper() for c in market.current().currency_aliases + (market.current().currency,)} \
            and cur not in ("ج.م", "جم", "جنيه مصري", "L.E", "L.E."):
        raise NotAStore(f"page prices in {cur[:10]}")
    out = []
    items = data.get("products")
    for x in (items if isinstance(items, list) else [])[:15]:
        if not isinstance(x, dict):
            continue
        price = x.get("price")
        if not isinstance(price, (int, float)) or price < 5 or not x.get("title"):
            continue
        link = join_url(url, x.get("url") or url)
        if not trust.is_shop_candidate(link):  # e.g. a link to another country's store
            continue
        cond = x.get("condition")
        old = x.get("old_price")
        out.append(Product(store=trust.store_name(link), title=str(x["title"])[:200], price=float(price), url=link,
                           old_price=float(old) if isinstance(old, (int, float)) and price < old <= price * 10 else None,
                           trusted=trust.is_known(link), condition=cond if cond in ("used", "refurbished") else None,
                           in_stock=x.get("in_stock") if isinstance(x.get("in_stock"), bool) else None))
    _name_restaurant(out, html)
    score, signals = trust.page_signals(html, url, False)
    for p in out:
        p.trust_score, p.trust_signals = (100, ["متجر مشهور"]) if p.trusted else (score, signals)
    return out


FOLLOWED_PAGE_PROMPT = """This is the text of one product page of an online store. A shopper wants the current price
of this product: {title}
The option the shopper wants of it: {wanted}
Read the price of THE product this page is for: the one in its title and main buy box at the top. Prices further down
belong to other items (related, sponsored, "customers also bought", bundles, accessories, other sellers' offers,
installments): never use them.
Reply JSON: {{"same_product": true if the page's main product is the followed product (same model; another size or
color is fine), "currency": "currency of the price, e.g. EGP",
"price": number or null (the current price of the main product exactly as written, not the crossed-out old price),
"choice_needed": true only if the page shows a price range ("1,500 - 2,400") or only per-option prices and no single
price for the product as it opens. Sizes or colors to pick don't matter when the page shows one current price (most
pages do): then false. If the page lists a price per size and the product names a size, give that size's price.
"in_stock": true | false | null,
"option": null when no option is wanted above, else {{"offered": true if the page lets you pick that option (or the
  product only comes in it), false if the page lists its choices (sizes, colors...) and it isn't one of them, null if
  the page doesn't show the choices; "available": true if that option can be bought now, false if the page marks it
  unavailable / sold out / greyed out ("(unavailable)" in the text), the VARIANTS data says out of stock, or only
  other options are in stock; null when nothing on the page says this option itself is in stock (a size menu that
  lists every size proves nothing, and neither does "in stock" for the product as a whole when it has options);
  "price": that option's own current price if the page writes one, else null}}}}
VARIANTS (when given) is the store's own data on each option's stock: trust it over the menus.
price is null when the page writes no current price for its main product. Never guess.
PAGE:
{text}"""


NEAR_TITLE_CHARS = 1200  # where a page names its product: its price is shown there too, before related items
MAIN_PRICE_CHARS = 6000  # page text for a main-price read: the top of the page, where the product and its price are


_CHOICE_OFF = re.compile(r"disabled|unavailable|out[-_ ]?of[-_ ]?stock|sold[-_ ]?out|\boos\b|not[-_ ]?available", re.I)
_CHOICE_TAG = re.compile(r"<(option|button|li|a|span|div|label)\b([^<>]*)>([^<>]{1,40})</\1>", re.I)


def _mark_choices(html: str) -> tuple[str, str]:
    """A page's choices (sizes, colors...) keep their state in tags and classes that page text loses: mark the ones
    the page greys out as "(unavailable)", and list all of them, so the LLM can tell which options can be bought.
    Returns (the page with marks, "choices: ..." or "")."""
    seen: list[str] = []

    def mark(m: re.Match) -> str:
        tag, attrs, text = m.group(1).lower(), m.group(2), " ".join(unescape(m.group(3)).split())
        off = bool(_CHOICE_OFF.search(attrs))
        if not text or not (tag == "option" or off):
            return m.group(0)
        item = text + (" (unavailable)" if off else "")
        if item not in seen and len(seen) < CHOICES_MAX:
            seen.append(item)
        return m.group(0) if not off else f"<{tag}{attrs}>{m.group(3)} (unavailable)</{tag}>"
    marked = _CHOICE_TAG.sub(mark, html)
    # every choice (the size list often comes after a long category menu: live 2026-12-11, Amazon's 30 categories
    # filled the list and its "43 EU" option, marked available, was cut off, so the size stayed "check it")
    return marked, ("CHOICES ON THE PAGE: " + " | ".join(seen)) if seen else ""


CHOICES_MAX = 400  # choices kept from one page
CHOICES_LLM = 1500  # characters of them in an LLM read


def _choices_for_llm(choices: str, wanted: str) -> str:
    """The page's choices for an LLM read, at most CHOICES_LLM characters: the ones named like the shopper's option
    first, so a long category menu doesn't push the size out."""
    if len(choices) <= CHOICES_LLM:
        return choices
    items = [x.strip() for x in choices.removeprefix("CHOICES ON THE PAGE: ").split(" | ") if x.strip()]
    words = _size_words(wanted) - _OPTION_WORDS if wanted else set()
    near = [x for x in items if words and words & _size_words(x.removesuffix(" (unavailable)"))]
    rest = [x for x in items if x not in near]
    return ("CHOICES ON THE PAGE: " + " | ".join(near + rest))[:CHOICES_LLM]


def _choice_off(wanted: str, choices: str) -> bool:
    """The page's own choices (the list after "CHOICES ON THE PAGE: ", from _mark_choices) grey out the shopper's option: exactly one
    choice is named with every word of it ("43", "XL") and the page marks that one unavailable. The LLM is told to
    answer "available: false" for exactly that, so no LLM call is needed for it."""
    if not choices:
        return False
    items = [x.strip() for x in choices.split(" | ") if x.strip()]
    labels = [(x.removesuffix(" (unavailable)"), not x.endswith(" (unavailable)"), None) for x in items]
    return (hit := _option_hit(wanted, labels)) is not None and not hit[1]


# The LLM's answer to a main-price read, by the exact text it was sent: the same page text read again (a second round
# of the same search, the next shopper's same request) gets the same answer with no new call. Only identical text
# hits, so a page whose price or stock changed since is read again.
READ_CACHE_SECONDS = 3600
_READ_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
READ_CACHE_MAX = 500


def _cached_read(prompt: str) -> dict | None:
    key = hashlib.sha1(prompt.encode("utf-8", "ignore")).hexdigest()
    got = _READ_CACHE.get(key)
    if got is None or time.time() - got[0] > READ_CACHE_SECONDS:
        return None
    return copy.deepcopy(got[1])


def _keep_read(prompt: str, data: dict) -> None:
    key = hashlib.sha1(prompt.encode("utf-8", "ignore")).hexdigest()
    _READ_CACHE[key] = (time.time(), copy.deepcopy(data))
    _READ_CACHE.move_to_end(key)
    while len(_READ_CACHE) > READ_CACHE_MAX:
        _READ_CACHE.popitem(last=False)


def _read_outcome(data: dict, wanted: str) -> str:
    """What a main-price read answered, for the live check (which pages the size check reads, and what for)."""
    if data.get("same_product") is not True:
        return "not this product"
    price = "price" if isinstance(data.get("price"), (int, float)) and not isinstance(data.get("price"), bool) else "no price"
    if not wanted:
        return price
    opt = data.get("option") if isinstance(data.get("option"), dict) else {}
    word = {True: "yes", False: "no", None: "?"}
    return f"{price}, offered {word.get(opt.get('offered'), '?')}, available {word.get(opt.get('available'), '?')}"


def _choice_state(wanted: str, choices: str) -> str:
    """The shopper's option in the page's own choice menu (the list after "CHOICES ON THE PAGE: "): "on" (listed),
    "off" (listed and greyed out), "absent" (the menu doesn't list it, or lists it more than once), "none" (no menu)."""
    if not choices:
        return "none"
    items = [x.strip() for x in choices.split(" | ") if x.strip()]
    labels = [(x.removesuffix(" (unavailable)"), not x.endswith(" (unavailable)"), None) for x in items]
    hit = _option_hit(wanted, labels)
    return "absent" if hit is None else "on" if hit[1] else "off"


def _free_price(url: str, html: str, title: str) -> Product | None:
    """The page's main price read the ways that need no LLM call (its text copy's one clear price, its buy box, the
    store's trusted recipe, the learned price reader), for a page whose size/color the store's learned habits settle
    (app/optionlearn.py). None when none of them is sure: the LLM reads the page."""
    if "<" not in html[:2000]:
        return _by_text(url, html, title)
    if got := _by_buybox(url, html, title):
        return got
    if got := recipes.read(url, html):
        price, stock = got
        if shows(_shown_numbers(html), price):
            return Product(store=trust.store_name(url), title=title or url, price=float(price), url=url,
                           trusted=trust.is_known(url), in_stock=stock)
    return _by_model(url, html, title)


def _main_price_text(url: str, html: str, title: str, wanted: str) -> tuple[str, list]:
    """The top of the page as text for a main-price read, and the store's own stock data per option."""
    words = [w for w in re.split(r"\W+", title) if len(w) > 2]
    marked, choices = _mark_choices(html) if wanted else (html, "")
    text = _page_text(marked, words, MAIN_PRICE_CHARS, base_url=url, top=True)
    if choices:
        text += "\n" + _choices_for_llm(choices, wanted)
    return text, extract_mod.variant_stock(html), choices


async def _read_main_price(url: str, html: str, title: str, spread: int = 0, wanted: str = "",
                           reuse: bool = False) -> Product | None:
    """A product page whose own product data doesn't settle the price (e.g. Amazon): the LLM reads only the main
    product's price. None when it isn't the followed product, the price depends on a choice (size, color) the page leaves
    open, or the page doesn't show that number: a price from a related item lower down must never become an alert.
    `wanted`: the option the shopper wants (e.g. "مقاس 46"). The page is read for it too: `option_ok` is False when
    the page doesn't offer it or marks it unavailable (price 0 then: never shown), True when it says it's in stock,
    None when the page doesn't say; the price is that option's price when the page writes one.
    `reuse`: (a search's result check) the same page text read within the hour gives that read's answer, no new
    call. Never for followed prices: an alert needs two separate reads that agree."""
    text, variants, all_choices = await asyncio.to_thread(_main_price_text, url, html, title, wanted)  # (off the loop)
    if variants and all(not ok for _, ok, _ in variants):  # every option sold out: the product is
        return Product(store=trust.store_name(url), title=title or url, price=0.0, url=url, trusted=trust.is_known(url),
                       in_stock=False, option=wanted or None, option_ok=False if wanted else None)
    if "<" not in html[:2000] and not extract_mod.text_prices_anywhere(html):
        return None  # the page's text shows no price at all: an LLM read can't confirm one
    if not wanted and "<" not in html[:2000] and (got := _by_text(url, html, title)):
        _count_read(False)  # the reader service's live copy of the page names it, one price and its buy button
        return got
    if "<" in html[:2000]:  # its two slow reads in a worker thread first (both kept): they held the server 2 s
        await asyncio.to_thread(lambda: buybox.read(html, url) and _shown_numbers(html))
    if (not wanted or _size_option_shown(wanted, title, html)) and (got := _by_buybox(url, html, title)):
        _count_read(False)
        return got if not wanted else _replace(got, **{"option": wanted, "option_ok": got.in_stock})
    if not wanted and (by_recipe := await asyncio.to_thread(recipes.read, url, html)):
        price, stock = by_recipe  # the store's learned recipe read this page: no LLM call
        if shows(_shown_numbers(html), price):
            _count_read(False)
            return Product(store=trust.store_name(url), title=title or url, price=float(price), url=url,
                           trusted=trust.is_known(url), in_stock=stock)
    if variants and wanted and (got := _by_variant(url, html, title, wanted, variants)):
        _count_read(False)
        return got
    page = "<" in html[:2000]
    choices = all_choices.removeprefix("CHOICES ON THE PAGE: ")
    state = _choice_state(wanted, choices) if wanted else "none"
    if wanted and page and _choice_off(wanted, choices):
        _count_read(False)  # the page greys out the shopper's size/color: not offered now
        return Product(store=trust.store_name(url), title=title or url, price=0.0, url=url, trusted=trust.is_known(url),
                       in_stock=None, option=wanted, option_ok=False)
    if wanted and not variants and state in ("on", "none"):
        # what this store's pages say about a size, learned from the LLM's reads of them (app/optionlearn.py): its
        # menu greys out sold-out sizes (a listed size is in stock), or its pages never say (the LLM's answer would be
        # "check the size" too). The price is then read the free way; when none is sure, the LLM reads the page.
        how = ("marks" if page and state == "on" and await asyncio.to_thread(optionlearn.trusted, "marks", url, page)
               else "silent" if await asyncio.to_thread(optionlearn.trusted, "silent", url, page) else None)
        if how and (got := await asyncio.to_thread(_free_price, url, html, title)) is not None:
            await asyncio.to_thread(optionlearn.used, how, url, page)
            _count_read(False, f"{trust.domain(url)} check (option): the store's "
                        + ("size menu" if how == "marks" else "pages never say the size") + ", learned")
            if got.in_stock is False:
                return _replace(got, **{"option": wanted, "option_ok": None})
            return _replace(got, **{"option": wanted, "option_ok": True if how == "marks" else None})
    model_said = None
    if not wanted and (got := await asyncio.to_thread(_by_model, url, html, title)):
        if not _model_spot_check():
            _count_read(False)
            return got
        model_said = got.price  # now and then the LLM reads it too, and the two are compared (shown by the live check)
    if variants and wanted:
        text += "\nVARIANTS: " + "; ".join(
            f"{label}: {'in stock' if ok else 'OUT OF STOCK'}" + (f" ({price:g})" if price else "")
            for label, ok, price in variants)[:1500]
    why = "" if "<" in html[:2000] or wanted else read_why(html, title)
    label = (f"{trust.domain(url)} check" + ("" if "<" in html[:2000] else " (text copy)")
             + (" (option)" if wanted else "") + (f": {why}" if why else ""))
    prompt = FOLLOWED_PAGE_PROMPT.format(title=title or url, wanted=wanted or "none", text=text)
    if reuse and (data := _cached_read(prompt)) is not None:
        _count_read(False, f"{label} -> read before: {_read_outcome(data, wanted)}")
    else:
        try:
            data = await llm.ask_json(prompt, prefer="bulk", spread=spread, step="read_price")
        except Exception:
            _count_read(True, f"{label} -> no answer")
            raise
        _count_read(True, f"{label} -> {_read_outcome(data, wanted)}")
        if reuse:
            _keep_read(prompt, data)
        if wanted and not variants and data.get("same_product") is True:  # the store learns how its pages show sizes
            opt = data.get("option") if isinstance(data.get("option"), dict) else {}
            await asyncio.to_thread(optionlearn.after_llm_read, url, page, state, "(unavailable)" in choices,
                                    opt.get("offered"), opt.get("available"))
    if data.get("same_product") is not True:
        return None
    stock = data.get("in_stock")
    stock = stock if isinstance(stock, bool) else None
    option_ok, price, choice_needed = None, data.get("price"), data.get("choice_needed") is True
    if wanted:
        opt = data.get("option") if isinstance(data.get("option"), dict) else {}
        if opt.get("offered") is False or opt.get("available") is False:
            return Product(store=trust.store_name(url), title=title or url, price=0.0, url=url,
                           trusted=trust.is_known(url), in_stock=stock, option=wanted, option_ok=False)
        option_ok = True if opt.get("offered") is True and opt.get("available") is True else None
        own = opt.get("price")
        if isinstance(own, (int, float)) and not isinstance(own, bool) and own >= 5 and shows(_shown_numbers(html), own):
            price, choice_needed = own, False  # the price of the shopper's own option
    cur = str(data.get("currency") or "").strip().upper()
    mk = market.current()
    if (choice_needed or not isinstance(price, (int, float)) or isinstance(price, bool) or price < 5
            or cur and cur not in {c.upper() for c in mk.currency_aliases + (mk.currency,)} | {"ج.م", "جم", "جنيه", "L.E", "L.E."}
            or not shows(_shown_numbers(html), price)):
        return None
    if model_said is not None:
        _count_read(True, f"{trust.domain(url)} model spot check: "
                    + ("agreed" if abs(model_said - float(price)) < 1 else f"model read {model_said:g}, the LLM {float(price):g}"))
    if not wanted:  # the store's recipe is checked against this read, or learned from it (after the answer)
        _later(recipes.after_llm_read(url, html, title or url, float(price)))
    return Product(store=trust.store_name(url), title=title or url, price=float(price), url=url,
                   trusted=trust.is_known(url), in_stock=stock, option=wanted or None, option_ok=option_ok)


def _kind_said(request: str) -> str:
    """No planner (every model busy): the one kind of product the shopper's words name, as the index writes it
    ("لابتوب للمذاكرة تحت 20 ألف" -> "laptop"), so the index's offers in the budget still come first. "" when the words
    name none or several kinds."""
    kinds = kinds_in(english_words(_without_budget(request)))
    if len(kinds) != 1:
        return ""
    key = next(iter(kinds))
    return next((k[1] for k in catalog.SECTION_KINDS.values() if k[0] == key), key)


_OPTION_WORDS = {"مقاس", "المقاس", "لون", "اللون", "سعة", "size", "color", "colour", "capacity"}


# Clothes sizes are written many ways ("XL", "X-Large", "Extra Large", "اكس لارج"): one name each, so the shopper's
# size and a store's option name match whichever way each wrote it.
_SIZE_NAMES = [(re.compile(p, re.I), n) for p, n in (
    (r"\b(?:3xl|xxxl|3x[- ]?large|xxx[- ]?large|triple[- ]?extra[- ]?large)\b|(?:3|ثري|تري) ?اكس ?لارج", "xxxl"),
    (r"\b(?:2xl|xxl|2x[- ]?large|xx[- ]?large|double[- ]?extra[- ]?large)\b|(?:2|دبل|تو) ?اكس ?لارج", "xxl"),
    (r"\b(?:x[- ]?large|extra[- ]?large)\b|اكس ?لارج", "xl"),
    (r"\b(?:x[- ]?small|extra[- ]?small)\b|اكس ?سمول", "xs"),
    (r"\blarge\b|(?<!اكس )(?<!اكس)لارج", "l"),
    (r"\bmedium\b|ميديم|ميديام", "m"),
    (r"\bsmall\b|(?<!اكس )(?<!اكس)سمول", "s"))]


# a unit written in Arabic or another way ("مل", "جيجا", "بوصة") is the same word as the store's ("ML", "GB", "inch"),
# and a number written onto its unit ("100ml", "256GB") is the number and the unit
_UNIT_WORDS = [(re.compile(rf"(?:{pat})"), unit) for unit, pat in AR_UNITS.items() if unit not in ("gram", "w")]
_GLUED_UNIT = re.compile(r"(?<![a-z])(\d+(?:\.\d+)?)(ml|gb|tb|kg|inch|مل|جيجا|كيلو)(?![a-z])")


# a color written in Arabic is the store's English color name ("أسود" / "سودا" = "black"), so an Arabic request
# matches a page's "Black" option or name
_COLOR_EN = {"اسود": "black", "سودا": "black", "سوداء": "black", "ابيض": "white", "بيضا": "white", "بيضاء": "white",
             "فضي": "silver", "سيلفر": "silver", "ذهبي": "gold", "دهبي": "gold", "جولد": "gold", "ازرق": "blue",
             "زرقا": "blue", "زرقاء": "blue", "كحلي": "navy", "احمر": "red", "حمرا": "red", "حمراء": "red", "اخضر": "green",
             "خضرا": "green", "خضراء": "green", "رمادي": "grey", "رصاصي": "grey", "جراي": "grey", "وردي": "pink",
             "بينك": "pink", "بمبي": "pink", "بنفسجي": "purple", "موف": "purple", "بني": "brown", "بيج": "beige",
             "اصفر": "yellow", "صفرا": "yellow", "برتقالي": "orange", "اورانج": "orange"}


def _color_en(word: str) -> str:
    w = _fold(word)
    w = w[2:] if w.startswith("ال") and w[2:] in _COLOR_EN else w
    return _COLOR_EN.get(w, word)


def _size_words(text: str) -> set[str]:
    text = _GLUED_UNIT.sub(r"\1 \2", normalize(text))
    for pattern, name in _SIZE_NAMES:
        text = pattern.sub(f" {name} ", text)
    words = {w for w in re.split(r"[\s،,/|:()-]+", text) if w}
    words = {next((unit for pat, unit in _UNIT_WORDS if pat.fullmatch(w)), w) for w in words}
    return {_color_en(w) for w in words} | {w.replace("gray", "grey") for w in words if w == "gray"}


def _colors_named(title: str) -> set[str]:
    """The colour words a product's name gives, in English ("أسود" = "black"): {} when it names none."""
    words = {_color_en(w) for w in re.findall(r"[a-z\u0600-\u06ff]+", _fold(title.lower()))}
    return {w.replace("gray", "grey") for w in words} & _PLAIN_COLORS


_PLAIN_COLORS = {"black", "white", "silver", "gold", "blue", "red", "green", "grey", "pink", "purple", "orange",
                 "yellow", "brown", "beige", "navy", "teal", "mint", "cream", "lavender", "burgundy", "olive"}


def _option_hit(wanted: str, variants: list) -> tuple | None:
    """The one option of the page's options data (extract.variant_stock) named with every word of the shopper's
    ("46", "XL", "Black"): (name, in stock, its own price or None); None when none or more than one is."""
    words = _size_words(wanted) - _OPTION_WORDS
    if not words:
        return None
    hits = [(label, ok, pr) for label, ok, pr in variants if words <= _size_words(label)]
    if len(hits) > 1:  # "43 EU" over "Category 43 long name": the labels that are most nearly the option itself
        extra = {label: len(_size_words(label) - words) for label, _, _ in hits}
        hits = [h for h in hits if extra[h[0]] <= min(extra.values()) + 1]
    # one size written two ways ("43" and "43 EU") is one size when the page says the same of both
    return hits[0] if hits and len({ok for _, ok, _ in hits}) == 1 and len({pr for _, _, pr in hits}) == 1 else None


def _left_to_pick(wanted: str, title: str) -> str:
    """The shopper's options less those the product's own name already says ("او دو تواليت، 100 مل" for "Dior Sauvage
    Eau de Toilette": "100 مل" is left to pick on the page). A part is said when every word of it is in the name
    (in English), or it names the same perfume concentration. Sizes always stay: they are picked on the page."""
    have = set(english_words(title).split()) | set(_fold(normalize(title)).split())
    left = []
    for part in [x.strip() for x in wanted.split("،") if x.strip()]:
        eng = english_words(part)
        if wanted_sizes(eng):
            left.append(part)
            continue
        words = eng.split() or _fold(normalize(part)).split()
        if words and all(_fold(w) in have for w in words) or concentration(part) and concentration(part) == concentration(title):
            continue
        left.append(part)
    return "، ".join(left)


def _only_option(wanted: str, title: str, variants: list) -> tuple | None:
    """A product sold in one option only (a shop's data lists a single "Default Title" choice): it is the shopper's
    when the wanted option is all sizes and the product's own name shows each ("Dior Sauvage EDT - 100ml" for
    "100 مل"). That one option, else None."""
    if len(variants) != 1:
        return None
    sizes = []
    for part in wanted.split("،"):
        eng = english_words(part)
        got = wanted_sizes(eng)
        if not got or eng.strip() != " ".join(f"{n} {u}" for n, u in got):
            return None  # a color or another feature: the page is read for it
        sizes += got
    return variants[0] if all(shows_size(title, n, u) for n, u in sizes) else None


def _by_variant(url: str, html: str, title: str, wanted: str, variants: list) -> Product | None:
    """The shopper's option read from the page's own options data (extract.variant_stock), no LLM call: exactly one
    option is named with every word of it ("46", "XL", "Black"); its stock, and its own price when the page shows it
    (else the product's one price when no option has a price of its own)."""
    if (hit := _option_hit(wanted, variants)) is None:
        return None
    _, ok, own = hit
    store = trust.store_name(url)
    if not ok:
        return Product(store=store, title=title or url, price=0.0, url=url, trusted=trust.is_known(url),
                       in_stock=False, option=wanted, option_ok=False)
    price = own if own and shows(_shown_numbers(html), own) else None
    if price is None and not any(pr for _, _, pr in variants) and (box := _by_buybox(url, html, title)):
        price = box.price
    if price is None:
        return None
    return Product(store=store, title=title or url, price=float(price), url=url, trusted=trust.is_known(url),
                   in_stock=True, option=wanted, option_ok=True)


def _same_name(title: str, name: str) -> bool:
    words = {normalize(w) for w in re.split(r"\W+", title) if len(w) > 2}
    named = {normalize(w) for w in re.split(r"\W+", name) if len(w) > 2}
    # (another number in place of one of its own, "256GB" for "128GB": a sibling model or size, not this one)
    return (bool(words) and len(words & named) >= max(2, 0.6 * min(len(words), len(named)))
            and not extract_mod._swapped(extract_mod._words(title), extract_mod._words(name)))


def read_why(text: str, title: str) -> str:
    """Why a text copy of the followed product's page wasn't read without the LLM (shown by the live check)."""
    got, why = extract_mod.read_text_copy(text, title)
    if why:
        return why
    if got[2] is None:
        m = extract_mod._TEXT_BUY.search(text.lower())
        return "no buy button or sold-out mark" + (f" (a buy word {m.start()} chars into the copy)" if m else " (no buy words in the copy)")
    return "another product's name" if not _same_name(title, got[0]) else "its price isn't shown"


def _by_text(url: str, text: str, title: str) -> Product | None:
    """The followed product's page as the reader service opened it just now (text, no tags), read with no LLM call
    (extract.main_product_text): it names this product, shows one clear price and a buy button or a sold-out mark."""
    if not (got := extract_mod.main_product_text(text, title)) or got[2] is None or not _same_name(title, got[0]):
        return None
    if not shows(_shown_numbers(text), got[1]):
        return None
    return Product(store=trust.store_name(url), title=title or got[0], price=float(got[1]), url=url,
                   trusted=trust.is_known(url), in_stock=got[2])


def _by_buybox(url: str, html: str, title: str) -> Product | None:
    """The followed product's page read by its buy box (app/buybox.py), no LLM call: only when the page names this
    product, shows one clear price and says whether it can be bought."""
    if "<" not in html[:2000] or not (got := buybox.read(html, url)) or got[2] is None:
        return None
    name, price, stock = got
    if not _same_name(title, name):
        return None  # the page's name isn't the followed product's
    if not shows(_shown_numbers(html), price):
        return None
    _in_thread(recipes.after_clear_read, url, html, float(price))  # the store learns from its clear pages too
    return Product(store=trust.store_name(url), title=title or name, price=float(price), url=url,
                   trusted=trust.is_known(url), in_stock=stock)


MODEL_SPOT_CHECK = 5  # every n-th page the learned price reader reads is still read by the LLM too
_model_reads = [0]


def _model_spot_check() -> bool:
    _model_reads[0] += 1
    return _model_reads[0] % MODEL_SPOT_CHECK == 0


def _by_model(url: str, html: str, title: str) -> Product | None:
    """The followed product's page read by the learned price reader (app/pricemodel.py), no LLM call: only when the
    page names this product, the model is sure of its price and the part of the page around it has its buy button
    (or says sold out)."""
    if "<" not in html[:2000] or not pricemodel.store_trusted(url) or not (got := pricemodel.read(html, url)):
        return None
    price, _, stock = got
    name = extract_mod.page_title(html) or ""
    if stock is None or not _same_name(title, name) or not shows(_shown_numbers(html), price):
        return None
    if stock and extract_mod._page_says_sold_out(html, extract_mod._visible_text(html), name):
        return None  # the page's data and its button disagree: the LLM reads it
    return Product(store=trust.store_name(url), title=title or name, price=float(price), url=url,
                   trusted=trust.is_known(url), in_stock=stock)


_BACKGROUND: set[asyncio.Task] = set()
_SIDE_WORK = ThreadPoolExecutor(max_workers=2, thread_name_prefix="side")


def _in_thread(fn, *args) -> None:
    """Work nobody waits for that blocks (the database), off the event loop; nothing when there's no loop."""
    run = _timed(fn, args, {})
    try:
        asyncio.get_running_loop().run_in_executor(None, run)
    except RuntimeError:
        if threading.current_thread() is not threading.main_thread():  # page reading in a worker thread
            _SIDE_WORK.submit(run)


def _later(coro) -> None:
    """Work nobody waits for (learning a store's page recipe), kept referenced until it ends."""
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


class NotAStore(Exception):
    """The LLM read the page: it isn't a place to buy (news, blog, review) or its prices are another currency."""


_ARTICLE_TYPE = re.compile(r'"@type"\s*:\s*"(?:NewsArticle|BlogPosting|Article|ReportageNewsArticle|AnalysisNewsArticle)"'
                           r"|<meta[^<>]+property=[\"']og:type[\"'][^<>]+content=[\"']article", re.I)
_BUY = re.compile(r"add.to.(?:cart|bag|basket)|buy now|[أا]ضف (?:إلى|الى|لل)|اشتري? الآن|"
                  r"\"@type\"\s*:\s*\"(?:Product|Offer)\"", re.I)


def _is_article(html: str) -> bool:
    """A news / blog page says so in its own page data (schema.org Article, og:type article) and has nothing to
    buy on it: no LLM read needed, and its site is probably no store."""
    return bool(_ARTICLE_TYPE.search(html)) and not _BUY.search(html)


class RobotsDisallowed(Exception):
    def __str__(self):
        return "robots.txt disallows" + (f" ({self.args[0]})" if self.args else "")


class RobotCheck(Exception):
    """The store answered with its "are you a robot?" page instead of the product (Amazon's captcha, a Cloudflare or
    Akamai challenge). We never try to get past it: the page counts as not opened."""

    def __str__(self):
        return "robot check page"


class HostSlow(Exception):
    """The site didn't answer our last requests in time: for a while its pages go straight to the reader service
    instead of holding a request slot until the timeout (live 2026-11-27: noon never answered, every search)."""

    def __str__(self):
        return "didn't answer lately"


# What each site did lately, kept in memory (one server process): which crawler name it lets in, whether it answers
# at all. Only to waste less time; every page is still opened (or skipped) under the same rules.
HOST_SLOW_AFTER = 2         # timeouts in a row before a site's pages skip our own request
HOST_SLOW_SECONDS = 1800    # ... for this long, then it's tried again
REFUSED_RETRY_WAIT = 2.0  # seconds before a page refused with a "come back later" robot check is asked once more
BOT_FIRST_SECONDS = 24 * 3600  # a site that refused the browser-like request but let our crawler name in: name first
UNREADABLE_AFTER = 2        # searches in a row where neither we nor the reader service opened a site's pages
UNREADABLE_SECONDS = 3 * 3600  # ... then its pages aren't picked for this long (their slots go to other stores)
MAX_PAGE_CHARS = 3_000_000  # a store page longer than this is cut (Amazon's biggest product pages are ~2 MB)
HOST_PARALLEL = 2           # pages of one site opened at the same time (all sites together: any number)
# ... except the big marketplaces (MARKETPLACES), built for far more: when a search's offers are mostly theirs
# (clothes and shoes are mostly Amazon's), two at a time made their pages queue past the deadline and every offer
# went through the reader and an LLM read instead (live 2026-12-09: a winter jacket in XL, 12 of 12 results on
# Amazon, the results check 24 s). From the server, 6 Amazon and 6 Jumia product pages at once all arrived in 5.6 s
# (2.3-4.2 s each), one after another took 32 s.
MARKETPLACE_PARALLEL = 6
_HOSTS: dict[str, dict] = {}
_HOST_SEMS: dict[tuple[int, str], asyncio.Semaphore] = {}
_ROBOT_CHECK = re.compile(r"validateCaptcha|api-services-support@amazon\.com|Type the characters you see|"
                          r"cf-chl-|challenge-platform|<title>\s*(?:Just a moment|Attention Required|Access Denied|"
                          r"Robot Check)", re.I)


def _host(url: str) -> dict:
    return _HOSTS.setdefault(trust.domain(url), {"timeouts": 0, "slow_until": 0.0, "bot_until": 0.0,
                                                 "unread": 0, "skip_until": 0.0, "opened": False})


def _host_sem(url: str) -> asyncio.Semaphore:
    key = (id(asyncio.get_running_loop()), trust.domain(url))
    if key not in _HOST_SEMS:
        if len(_HOST_SEMS) > 500:
            _HOST_SEMS.clear()
        big = any(trust._match(trust.domain(url), d) for d in MARKETPLACES)
        _HOST_SEMS[key] = asyncio.Semaphore(MARKETPLACE_PARALLEL if big else HOST_PARALLEL)
    return _HOST_SEMS[key]


def _search_page_cards(html: str, url: str) -> list[Product]:
    return shopify.parse_suggest(html, url, trust.store_name(url)) or parse_amazon_cards(html, trust.store_name(url), url)


def _is_robot_check(html: str) -> bool:
    """A challenge page is small and has no product in it; a real product page that mentions "captcha" (a login
    form) has its own product data."""
    return len(html) < 80_000 and bool(_ROBOT_CHECK.search(html)) and not _BUY.search(html)


def site_skipped(url: str) -> bool:
    """Neither we nor the reader service opened this site's pages in the last searches: don't spend a slot on it.
    A well-known store that did open for us before (Jumia: slow some evenings, fine again later) keeps its slots:
    losing a big store's offers costs a shopper far more than one slow page (live 2026-11-28: Jumia skipped in 5 of 8
    searches)."""
    h = _host(url)
    return h["skip_until"] > time.time() and not (h.get("opened") and trust.is_known(url))


def _note_unreadable(domains: set[str], worked: set[str]) -> None:
    for d in domains | worked:
        h = _host("https://" + d)
        if d in worked:
            h["unread"], h["skip_until"] = 0, 0.0
            continue
        h["unread"] += 1
        if h["unread"] >= UNREADABLE_AFTER:
            h["skip_until"] = time.time() + UNREADABLE_SECONDS
            log.info("web: %s didn't open for us or the reader %d times: skipped for %d h", d, h["unread"],
                     UNREADABLE_SECONDS // 3600)


PAGE_REUSE_SECONDS = 90       # a store page opened this recently (in this search) is used again, not opened again
PAGE_REUSE_CHARS = 2_000_000  # all pages kept for that together (memory: the free server has 512 MB)
_PAGES_KEPT: "OrderedDict[str, tuple[float, list[Product], str]]" = OrderedDict()
_PAGES_OPENING: dict[tuple[int, str], asyncio.Task] = {}
_PAGE_WAITERS: dict[asyncio.Task, int] = {}  # callers still waiting for each page being opened
PARSE_PARALLEL = 2  # store pages parsed at the same time: the free server has a tenth of a CPU, so more threads only
# fight over Python's lock (the event loop with them: Render's 5 s health check missed, server restarted)
_PARSE_SEMS: dict[int, asyncio.Semaphore] = {}


def _parse_sem() -> asyncio.Semaphore:
    key = id(asyncio.get_running_loop())
    if key not in _PARSE_SEMS:
        if len(_PARSE_SEMS) > 50:
            _PARSE_SEMS.clear()
        _PARSE_SEMS[key] = asyncio.Semaphore(PARSE_PARALLEL)
    return _PARSE_SEMS[key]


def _kept_page(url: str) -> tuple[list[Product], str] | None:
    got = _PAGES_KEPT.get(url)
    if not got or time.monotonic() - got[0] > PAGE_REUSE_SECONDS:
        return None
    return copy.deepcopy(got[1]), got[2]  # (the caller changes its offers: each gets its own)


def _keep_page(url: str, products: list[Product], html: str) -> None:
    now = time.monotonic()
    _PAGES_KEPT.pop(url, None)
    _PAGES_KEPT[url] = (now, products, html)  # (the opening's own result: every caller gets a copy of it)
    size = sum(len(h) for _, _, h in _PAGES_KEPT.values())
    while _PAGES_KEPT and (size > PAGE_REUSE_CHARS or now - next(iter(_PAGES_KEPT.values()))[0] > PAGE_REUSE_SECONDS):
        _, (_, _, h) = _PAGES_KEPT.popitem(last=False)
        size -= len(h)


async def _fetch_page(client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str,
                      timeout: float = 0, even_slow: bool = False, patient: bool = False) -> tuple[list[Product], str]:
    """One store page, read (see _open_page). A page this search opened a moment ago (the first results' check, the
    web round, the final check often want the same product page, at the same time) is opened and parsed once: on
    the free server's small CPU, parsing the same 2 MB page again cost seconds. The copy is at most
    PAGE_REUSE_SECONDS old: still the store's page as it is now. Background checks (`patient`) always open it."""
    if patient or not PAGE_REUSE_SECONDS:
        return await _open_page(client, sem, url, timeout, even_slow, patient)
    if (kept := _kept_page(url)) is not None:
        return kept
    key = (id(asyncio.get_running_loop()), url)
    task = _PAGES_OPENING.get(key)
    mine = task is None
    if mine:
        task = asyncio.ensure_future(_open_page(client, sem, url, timeout, even_slow))
        _PAGES_OPENING[key] = task

        def done(t: asyncio.Task) -> None:
            _PAGES_OPENING.pop(key, None)
            if not t.cancelled() and t.exception() is None:
                _keep_page(url, *t.result())
        task.add_done_callback(done)
    _PAGE_WAITERS[task] = _PAGE_WAITERS.get(task, 0) + 1
    try:
        products, html = await asyncio.shield(task)  # (one caller giving up doesn't stop the others' page)
    except asyncio.CancelledError:
        # the last caller gave up (its deadline): the page is stopped too. Left running, it was still fetched and
        # parsed after every step had moved on, on the free server's small CPU (live 2026-12-02: "pages" 30 s, the
        # health check missed and the server restarted mid-search)
        if _PAGE_WAITERS.get(task, 0) <= 1 and not task.done():
            task.cancel()
        raise
    except (RuntimeError, httpx.TransportError):
        if mine:
            raise
        # the page was being opened with another step's connection, closed when that step ended: open it ourselves
        return await _open_page(client, sem, url, timeout, even_slow)
    finally:
        left = _PAGE_WAITERS.get(task, 1) - 1
        if left > 0:
            _PAGE_WAITERS[task] = left
        else:
            _PAGE_WAITERS.pop(task, None)
    return copy.deepcopy(products), html


async def _open_page(client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str,
                     timeout: float = 0, even_slow: bool = False, patient: bool = False) -> tuple[list[Product], str]:
    """`timeout`: this page's own time (else PAGE_TIMEOUT, more for a well-known store's big pages). `even_slow`: asked
    even while its site counts as slow (a big store's own search page: no reader copy can stand in for it).
    `patient`: a background check (today's deals list), where nobody waits: the page gets PATIENT_PAGE_TIMEOUT, and a
    slow answer neither makes the site "slow" for shoppers' searches nor is skipped for it (live 2026-11-28: two
    slow Jumia pages in a row left 189 of its 194 deals unchecked for the rest of the run)."""
    await llm.shopper_first()  # (background checks: after the shoppers' searches)
    host = _host(url)
    # a well-known store that answered us before is always asked itself: its slowness is mostly our own busy CPU
    # during a search, and the reader can't stand in for it (Jumia shows the reader a challenge page, live 2026-12-02)
    if host["slow_until"] > time.time() and not (even_slow or patient) and not (host["opened"] and trust.is_known(url)):
        raise HostSlow()
    timeout = timeout or (PATIENT_PAGE_TIMEOUT if patient else KNOWN_PAGE_TIMEOUT if trust.is_known(url) else PAGE_TIMEOUT)
    # the store's crawler rules apply to our own requests too, not only to the reader service (cached per site)
    if not await asyncio.wait_for(fetchers.robots_allows(client, url), timeout=PAGE_TIMEOUT):
        raise RobotsDisallowed(fetchers.robots_reason(url))
    # background work (price pages, deals): only a few store pages held in memory at once, from download to parsed.
    # A batch of 25 pages downloaded together waited for the 2 parse slots with every page (up to 3 MB, more as a
    # Python string) in memory, next to the price list: Render's 512 MB ran out as the price pages job began
    # (2026-12-22 20:21 and 2026-12-27 00:01 UTC). Shoppers' pages don't wait for these slots.
    async with (_background_pages() if llm.in_background() else contextlib.nullcontext()):
        async with _host_sem(url), sem:  # (its site's turn first: no shared slot held while it waits)
            # one page gets PAGE_TIMEOUT in all (a site that sends a trickle never ends a read timeout)
            try:
                r = await asyncio.wait_for(_get_page(client, url, host, timeout), timeout=timeout)
            except (asyncio.TimeoutError, httpx.TimeoutException):
                if patient:
                    raise
                host["timeouts"] += 1
                if host["timeouts"] >= HOST_SLOW_AFTER:
                    host["slow_until"] = time.time() + HOST_SLOW_SECONDS
                    log.info("web: %s timed out %d times in a row: reader service only for %d min", trust.domain(url),
                             host["timeouts"], HOST_SLOW_SECONDS // 60)
                raise
        host["timeouts"] = 0
        r.raise_for_status()
        host["opened"], host["slow_until"] = True, 0.0  # it answered in time: no longer a slow site
        # reading a page is CPU work: in a worker thread, so the server keeps answering (Render's health check gives
        # 5 s; 20 pages parsed on the event loop of a free instance's slow CPU went past that, live 2026-11-28)
        async with _parse_sem():  # (a page whose caller gave up while it waited here is never parsed)
            return await asyncio.to_thread(_parse_page, url, r)


BACKGROUND_PAGES_AT_ONCE = 6  # background store pages in memory at the same time (download + parse)
_BG_PAGE_SEMS: dict[int, asyncio.Semaphore] = {}


def _background_pages() -> asyncio.Semaphore:  # one per event loop (the tests start several)
    key = id(asyncio.get_running_loop())
    if key not in _BG_PAGE_SEMS:
        if len(_BG_PAGE_SEMS) > 50:
            _BG_PAGE_SEMS.clear()
        _BG_PAGE_SEMS[key] = asyncio.Semaphore(BACKGROUND_PAGES_AT_ONCE)
    return _BG_PAGE_SEMS[key]


# Parts of a page no reader looks at: style sheets, comments, drawings, and scripts that are only code (no product
# data or price in them). Cut once when the page arrives, every later reader of the page (product data, buy box,
# cards, the price model, the LLM's text) has 20-30% less to go through: on the free server's slow CPU, reading
# Amazon's ~1 MB product pages took 1-3 s each while 12 opened at once (live 2026-12-02).
_PAGE_NOISE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>|<style\b[^>]*>.*?</style\s*>|<!--.*?-->|<svg\b.*?</svg\s*>",
                         re.S | re.I)
_SCRIPT_DATA = re.compile(r"price|sku|offer|product|stock|currency", re.I)


def _trim_page(html: str) -> str:
    def cut(m: re.Match) -> str:
        if m.group(0)[:7].lower() != "<script":
            return ""
        if "json" in m.group(1).lower() or _SCRIPT_DATA.search(m.group(2)):
            return m.group(0)
        return "<script></script>"
    return _PAGE_NOISE.sub(cut, html)


# a link to a file (a restaurant's menu is often a PDF or a picture): no page to read, and its bytes read as text take
# ten times their size in memory (a 39 MB PDF: 290 MB)
_FILE_TYPES = re.compile(r"\s*(?:image|video|audio|font)/|\s*application/(?:pdf|zip|octet-stream|vnd\.|msword|x-)", re.I)


def _parse_page(url: str, r: httpx.Response) -> tuple[list[Product], str]:
    kind = r.headers.get("content-type", "")
    if _FILE_TYPES.match(kind) and "html" not in kind and "json" not in kind:
        raise netguard.TooBig(f"a file, not a page ({kind[:40]})", request=r.request)
    html = r.text[:MAX_PAGE_CHARS]  # a huge page costs memory and time and holds no more products
    if _is_robot_check(html):
        raise RobotCheck()
    html = _trim_page(html)
    try:  # keep the latest copy of each store page so parsing problems can be checked later
        WEB_DEBUG.mkdir(parents=True, exist_ok=True)
        (WEB_DEBUG / f"{trust.domain(url)}.html").write_text(html, encoding="utf-8")
    except OSError:
        pass
    products = _cheapest_variant(extract_products(html, trust.store_name(url), str(r.url)))[:MAX_PER_PAGE]
    _name_weak_titles(products, html)
    _name_restaurant(products, html)
    for p in products:
        p.store = trust.store_name(p.url or url)
        p.trusted = trust.is_known(p.url or url)
    score, signals = trust.page_signals(html, str(r.url), bool(products))
    for p in products:
        p.trust_score, p.trust_signals = (100, ["متجر مشهور"]) if p.trusted else (score, signals)
    return products, html


_SIZE_ONLY_WORDS = {"ml", "مل", "ملي", "مللي", "g", "gm", "gram", "جم", "جرام", "kg", "كيلو", "gb", "tb", "جيجا", "تيرا",
                    "inch", "بوصة", "انش", "l", "لتر", "liter", "litre", "pcs", "قطعة", "x"}


def _weak_title(title: str) -> bool:
    """A name that is only a size or option ("100 مل", "256GB / Black" has a word, "50 ml" hasn't): a product
    page's data names its options this way, and a shopper can't tell from it what the offer is."""
    words = re.findall(r"[^\W\d_]+", (title or "").lower())
    return not [w for w in words if w not in _SIZE_ONLY_WORDS] or _options_only(title)


_SIZE_LABEL = re.compile(r"(?:[2-6]?x{0,4}[sml]|[2-6]xl|one size|free size|\d{1,3}(?:[.,]\d)?(?: ?(?:gb|tb|ml|cm|kg|g|جيجا|مل|سم))?|"
                         r"small|medium|large|x-large)", re.I)


def _options_only(title: str) -> bool:
    """A Shopify variant's own name, its options joined by " / " with a size among them ("White / M", "S / أبيض /
    رقبة دائرية"): five of 14 undershirts were shown so (live 2026-12-30)."""
    parts = [x.strip() for x in (title or "").split(" / ")]
    return len(parts) > 1 and all(len(x.split()) <= 4 for x in parts) and any(_SIZE_LABEL.fullmatch(x) for x in parts)


def _name_weak_titles(products: list[Product], html: str) -> None:
    """Offers named only by their option get the page's own product name in front of it (live 2026-11-28: a Dior
    Sauvage offer shown as "100 مل")."""
    if not any(_weak_title(p.title) for p in products):
        return
    name = extract_mod.page_title(html)
    if not name or _weak_title(name):
        return
    for p in products:
        if _weak_title(p.title):
            p.title = name if p.title.strip().lower() in name.lower() else f"{name} - {p.title.strip()}"[:200]


AT_RESTAURANT = " · مطعم "
MENU_PRICE_NOTE = "السعر من منيو منشور على الموقع، اتأكد منه مع المطعم قبل ما تطلب"


def _name_restaurant(products: list[Product], html: str) -> None:
    """A meal read from a menu says whose it is: the menu sites' cards were "لمة العيلة 209" by "menuwy", and no shopper
    could tell which restaurant to call (live 2027-01-01)."""
    name = extract_mod.restaurant_name(html) if products else None
    for p in products if name else []:
        if _fold(name) not in _fold(p.title):
            p.title = f"{p.title[:200 - len(name) - len(AT_RESTAURANT)]}{AT_RESTAURANT}{name.removeprefix('مطعم ')}"


def _note_menu_prices(picks: list[Product]) -> None:
    """A menu on a site can be older than the restaurant's own (menuwy 259, the restaurant 269 for one meal)."""
    for p in picks:
        if AT_RESTAURANT in p.title:
            _add_note(p, MENU_PRICE_NOTE)


def _refused(r: httpx.Response) -> bool:
    """The store turned our browser-looking request away: a 403, or a robot-check page (Amazon answers Render's
    requests with a 503 "Type the characters you see" page now and then, live 2026-12-02, but its pages open for our
    crawler name). Only a small page is decoded to look, so a real page costs nothing here."""
    return r.status_code == 403 or (r.status_code in (200, 202, 429, 503) and len(r.content) < 80_000
                                    and _is_robot_check(r.text))


async def _get_page(client: httpx.AsyncClient, url: str, host: dict, timeout: float = 0) -> httpx.Response:
    """Our usual request; some stores (Jumia, Amazon now and then) refuse browser-looking requests but welcome a
    crawler that says who it is (their robots.txt asks for that): then once more under our own crawler name, and that
    name first next time."""
    bot_first = host["bot_until"] > time.time()
    timeout = timeout or PAGE_TIMEOUT
    t0 = time.monotonic()
    r = await client.get(url, headers=catalog.BOT_HEADERS if bot_first else HEADERS, follow_redirects=True,
                         timeout=timeout)
    if not bot_first and _refused(r):
        r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=timeout)
        if r.status_code < 400:
            host["bot_until"] = time.time() + BOT_FIRST_SECONDS
    # "come back later" (a 503/429 robot check, not a 403): Amazon turns the server's address away in waves, a page
    # refused one second opens a few seconds later (live 2026-12-10 21:20-21:27 UTC: /dp/ pages 503 in one check, 200
    # for our crawler name in the next). Once more under our crawler name after a short pause, when the page's time
    # still has room for it; a second refusal stands (we never get past a robot check, only ask again later)
    if r.status_code != 403 and _refused(r) and time.monotonic() - t0 + REFUSED_RETRY_WAIT + 4 < timeout:
        host["refused"] = host.get("refused", 0) + 1
        await asyncio.sleep(REFUSED_RETRY_WAIT * (0.75 + random.random() / 2))
        r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=timeout)
        if not _refused(r):
            host["refused_then_opened"] = host.get("refused_then_opened", 0) + 1
    # a store turning us away right now: its offers from our price list wait behind other stores' for a while (they
    # couldn't be checked on their pages, so they'd never be shown: live 2026-12-10, 4 of 5 study laptops the judge
    # picked were Amazon's while Amazon answered 503, and the answer had 1 laptop)
    host["refusing_until"] = time.time() + REFUSING_SECONDS if _refused(r) else 0.0
    return r


REFUSING_SECONDS = 20 * 60


def refusing(url: str) -> bool:
    """The store's pages turned us away at the last try, a few minutes ago at most."""
    return _HOSTS.get(trust.domain(url), {}).get("refusing_until", 0.0) > time.time()


def _reachable_first(offers: list[Product]) -> list[Product]:
    """Offers of stores whose pages open for us now, then (only when those are few) the ones of stores turning us
    away, which may open again by the time they're checked."""
    ok = [p for p in offers if not refusing(p.url)]
    return ok if len(ok) >= MIN_RESULTS else ok + [p for p in offers if refusing(p.url)]


def _listed_products(html: str, url: str, words: str) -> list[Product]:
    """The products of a listing page read from its product cards (app/cards.py, or Amazon's own card layout), no
    LLM call: the ones whose names share a word with the request, best first. [] when the page isn't clearly a
    list of priced products, or none of its products is about the request: the LLM reads it then, as before."""
    store = trust.store_name(url)
    products = cards_mod.listing_cards(html, store, url) or parse_amazon_cards(html, store, url)
    if not products:
        return []
    wanted = {_stem(w) for w in re.findall(r"\w+", _fold(words))
              if w not in _SEARCH_NOISE and w not in FILLER and (len(w) >= 3 or w.isdigit())}
    scored = []
    for p in products:
        title = _fold(p.title)
        hits = sum(1 for w in wanted if (_has_word(title, w) if w.isdigit() else w in title))
        if hits:
            scored.append((hits, p))
    if not scored:
        log.info("web: %s lists %d products, none about the request: the LLM reads it", trust.domain(url),
                 len(products))
        return []
    scored.sort(key=lambda x: -x[0])
    picked = _cheapest_variant([p for _, p in scored])[:MAX_PER_PAGE]
    score, signals = trust.page_signals(html, url, True)
    for p in picked:
        p.store = trust.store_name(p.url or url)
        p.trusted = trust.is_known(p.url or url)
        p.trust_score, p.trust_signals = (100, ["متجر مشهور"]) if p.trusted else (score, signals)
    log.info("web: %s read from its product cards (no LLM): %d of %d products", trust.domain(url), len(picked),
             len(products))
    return picked


MENU_DISHES = 8  # so many different names under one link: a restaurant's menu, not one product's variants
# what a menu sells beside its meals (at the start of its name, folded)
_MENU_EXTRA = re.compile(r"\W*(?:(?:كومبو|combo)\W*$|(?:خليها|اعملها|حولها|make it)\b|(?:ال)?(?:صوص|صلص|ميا|ماء|كاتشب|كاتشاب|مايونيز|ثومي|تومي|طحين|مخلل|عيش|خبز|اكسترا|اضاف|زياد|كوكا|كولا|"
                         r"ڤي كولا|في كولا|فيكولا|بيبسي|سبرايت|سفن|فانتا|ميرندا|ريد بول|عصير|مشروب|شاي|قهوه|نسكافيه|كان |كول ?سلو|سلط|"
                         r"بطاطس|ارز|جبنه|شطه)|(?:extra|add|sauces?|ketchup|mayo|garlic|water|mineral|small water|pepsi|coca|coke|"
                         r"v[- ]?cola|sprite|7 ?up|fanta|juice|soft drink|drinks?|tea|coffee|bread|pickles?|cole ?slaw|fries|"
                         r"french fries|salad|dip|ranch|bbq)\b)|.*(?:\b(?:sauce|dip|juice|water)|صوص|كاتشب|عصير)\W*$", re.I)
_MENU_DEAL = re.compile(r"عرض|وجب|بوكس|مجان|عائل|\b(?:offer|deal|meal|box|family)\b", re.I)
_MENU_MEAL = re.compile(r"بيتزا|برجر|ساندو?[يت]?[وت]?ش|فراخ|دجاج|شاورم|مشوي|\b(?:"
                        r"pizza|burger|sandwich|chicken|shawerma|shawarma)\b", re.I)


def menu_extra(title: str) -> bool:
    """A sauce, a drink or an add-on of a restaurant's menu, not something to eat as a meal."""
    return bool(_MENU_EXTRA.match(_fold(title or "")))


def _menu_meals(group: list[Product]) -> list[Product]:
    """A menu's meals, when one link has a whole menu: its cheapest line was a 5 EGP ketchup or a bottle of water, the
    only thing of that restaurant a shopper saw (live 2027-01-01). Any other group is left as it is."""
    if len({_fold(p.title) for p in group}) < MENU_DISHES \
            or not any(_MENU_MEAL.search(_fold(p.title)) or _MENU_DEAL.search(_fold(p.title)) for p in group):
        return group
    meals = [p for p in group if not menu_extra(p.title)]
    return ([p for p in meals if _MENU_DEAL.search(_fold(p.title))]  # its deals and set meals before a single dish
            or [p for p in meals if _MENU_MEAL.search(_fold(p.title))] or meals or group)


def _cheapest_variant(products: list[Product]) -> list[Product]:
    """One entry per product link (variants share it): fix x100 outliers, keep the cheapest, drop junk prices."""
    by_url: dict[str, list[Product]] = {}
    for p in products:
        by_url.setdefault(p.url, []).append(p)
    out = []
    for group in by_url.values():
        prices = sorted(p.price for p in group)
        base = prices[0]
        for p in group:
            # stored in piasters while siblings are in pounds. Only big whole numbers, as extract_products does: a
            # restaurant's menu has every dish under one link, and next to a 10 EGP sauce the 595 pizza deal became
            # 5.95 (a shopper's search, 2026-12-28)
            if (len(group) > 1 and p.price >= 20000 and p.price == int(p.price) and p.price >= 50 * base
                    and base * 1000 > p.price / 100 >= base / 2):
                p.price /= 100
        group = _menu_meals([p for p in group if p.price >= 5])
        if group:
            # an in-stock variant before a cheaper one that's sold out
            out.append(min(group, key=lambda p: (p.in_stock is False, p.coupon_price or p.price)))
    return out


JUDGE_BUDGET = 20  # seconds for the judge across models: when the free ones are busy, the cheapest fitting offers instead
STORE_RETRY_WAIT = 1.5  # seconds before asking a busy store's search page once more
# the big stores' own search pages, read with no LLM call. The first results don't wait for them (FIRST_STORE_WAIT)
# and the web round takes longer, so a slow answer costs little; cut at 12 s, Amazon's and B.TECH's search pages
# were lost while the server's CPU was busy (live 2026-12-02: "iPhone 16 Pro" both TimeoutError, 1 result)
STORE_SEARCH_DEADLINE = 18
STORE_SEARCHES = {"EG": ["https://www.amazon.eg/s?k={q}&language=en_AE", "https://btech.com/en/s?q={q}"],
                  "SA": ["https://www.amazon.sa/s?k={q}&language=en_AE"],
                  "AE": ["https://www.amazon.ae/s?k={q}&language=en_AE"]}
# beauty and personal-care shops searched too when the request is for one of those products (Shopify shops answer a
# public search address with their products as data, app/stores/shopify.py)
BEAUTY_SEARCHES = {"EG": ["https://sourcebeauty.com" + shopify.SUGGEST, "https://www.bloompharmacy.com" + shopify.SUGGEST,
                          "https://drdawoodstore.com" + shopify.SUGGEST, "https://eg.feel22.com" + shopify.SUGGEST,
                          "https://www.pinkngreens.com" + shopify.SUGGEST,
                          "https://alfouadpharmacies.com/en" + shopify.SUGGEST]}
# electronics and appliance shops searched too when the request is for one of those (mahdy 2026-12-22: Dream 2000,
# good prices and offers on electronics). Its English pages ("/en") name the products in English, like our searches
ELECTRONICS_SEARCHES = {"EG": ["https://dream2000.com/en" + shopify.SUGGEST, "https://myxprs.com" + shopify.SUGGEST]}
# buy-and-sell sites of used devices, searched only when the shopper wants a used one (or a phone no longer made):
# their offers are private sellers' ads, each marked so on its card (app/ads.py), the old ones never shown
USED_SEARCHES = {"EG": [("https://vatix.store/products?q={q}", re.compile(r"")),
                        ("https://hatbe3.com/search?q={q}", re.compile(r"iphone|ipad|macbook|imac|airpods|apple", re.I))]}


def used_searches(plan: dict, raw: str) -> list[str]:
    """Those sites' search pages for this request, by the model's own name ("iPhone XS Max"); [] when the shopper
    doesn't want a used device."""
    request = str(plan.get("request") or raw or "")
    if not _WANTS_USED.search(_fold(f"{request} {raw or ''}")) or _is_part(raw) or _is_part(request):
        return []
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    brand, model, kind = (str(want.get(k) or "").strip() for k in ("brand", "model", "kind"))
    if old := lettered_model(english_words(request).split()):
        name = f"iPhone {_lettered_name(old)}"
    else:
        name = model if not brand or brand.lower() == "apple" or brand.lower() in model.lower() else f"{brand} {model or kind}"
        name = name.strip() or kind
    if not re.fullmatch(r"[A-Za-z0-9 .&+'-]{2,60}", name) or not is_electronics(f"{kind} {name}"):
        return []
    return [url.format(q=quote_plus(name)) for url, sells in USED_SEARCHES.get(market.current().code, [])
            if sells.search(f"{brand} {name}")]


def _is_used_search(url: str) -> bool:
    return any(url.startswith(t.split("{q}")[0]) for t, _ in USED_SEARCHES.get(market.current().code, []))


_ELECTRONICS = re.compile(
    r"phone|mobile|iphone|galaxy|redmi|tablet|ipad|laptop|notebook|macbook|computer|monitor|printer|router|"
    r"headphone|headset|earbud|earphone|airpods|speaker|smart ?watch|smart ?band|console|playstation|\bps5\b|xbox|"
    r"gaming|power ?bank|charger|camera", re.I)


def is_electronics(q: str) -> bool:
    return bool(_ELECTRONICS.search(q) or _KINDS_FOR["appliances"].search(q))
# a store search page's own price filter (Amazon: piasters / halalas), added for a budget with no exact model: a plain
# search for "laptop" lists the store's best sellers, mostly far over a budget like 20,000 (live 2026-12-06: no laptop
# under 51,000 in our index, 0 results for "لابتوب للمذاكرة تحت 20 ألف")
BUDGET_FILTERS = {"amazon.": "&rh=p_36%3A{lo}-{hi}"}


# stores the owner wants in every search of some kinds of product (mahdy 2026-12-11: El Boghdady for electrical
# appliances): their own search page is read for each such request, and each of their offers that fits is kept in
# the answer (never cut to make room for others). Shown in price order like every other offer, and checked on its own
# page first like every other offer. {q}: a few words of the request (these stores' search wants every word to match)
PREFERRED_STORES = {"EG": [{"search": "https://elboghdadystore.com/shop?q={q}", "for": "appliances"}]}
_KINDS_FOR = {"appliances": re.compile(
    r"refrigerator|fridge|freezer|washing machine|washer|dryer|dishwasher|air ?condition|\bac\b|\btv\b|television|"
    r"screen|cooker|stove|oven|microwave|heater|vacuum|\bfan\b|blender|mixer|food processor|air ?fryer|fryer|kettle|"
    r"\biron\b|toaster|coffee (?:machine|maker)|water (?:dispenser|cooler)|cooler|hood|dough|grill|"
    r"ثلاج|تلاج|فريزر|غسال|تكي?يف|شاش|تلي?فزيون|بوتا?جاز|فرن|ميكرو|سخان|مكنس|مروح|خلاط|عجان|كب[ةه]|فراير|قلاي|"
    r"كاتل|غلاي|مكوا|توستر|كوفي|مبرد|كولدير|شفاط|دفاي|هاند بليندر|محضر", re.I)}


def preferred_domains() -> set[str]:
    return {trust.domain(s["search"]) for s in PREFERRED_STORES.get(market.current().code, [])}


def is_preferred(url: str) -> bool:
    d = trust.domain(url or "")
    return any(trust._match(d, p) for p in preferred_domains())


def _preferred_queries(plan: dict, raw: str) -> list[str]:
    """Short searches for a preferred store's own search (it wants every word to match: "ثلاجة شارب" finds them,
    "ثلاجة شارب 16 قدم نوفروست" finds nothing): the first Arabic words of the request, and the planner's English
    brand + kind (the store's search knows "Sharp refrigerator")."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    words = [w for w in re.findall(r"[\u0600-\u06FF]+", plan.get("request") or raw)
             if len(w) >= 3 and w not in _SEARCH_NOISE and w not in FILLER][:2]
    eng = " ".join(str(want.get(k) or "").strip() for k in ("brand", "kind") if want.get(k)).strip()
    return list(dict.fromkeys(q for q in (" ".join(words), eng) if q))[:2]


def preferred_searches(plan: dict, raw: str) -> list[str]:
    """The preferred stores' search pages for this request ([] when it isn't a kind they're preferred for)."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    text = " ".join([str(want.get("kind") or ""), plan.get("request") or "", raw or ""])
    qs = _preferred_queries(plan, raw)
    return [s["search"].format(q=quote_plus(q)) for s in PREFERRED_STORES.get(market.current().code, [])
            if _KINDS_FOR.get(s["for"], re.compile(r"(?!)")).search(text) for q in qs]


def _budget_urls(templates: list[str], q: str, minp, maxp) -> list[str]:
    """The search pages of the stores that filter by price, for this budget."""
    if not maxp:
        return []
    lo, hi = int((minp or 0) * 100), int(maxp * 100)
    return [t.format(q=quote_plus(q)) + f.format(lo=lo, hi=hi) for t in templates
            for key, f in BUDGET_FILTERS.items() if key in t]


def brand_kind_query(plan: dict) -> str:
    """"<brand> <kind>" in English when the plan names both and no exact model, else "": the widest search that is
    still what the shopper asked for."""
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    brand, kind = str(product.get("brand") or "").strip(), str(product.get("kind") or "").strip()
    if not (brand and kind) or product.get("model") or not re.fullmatch(r"[A-Za-z0-9 .&+'-]{2,60}", f"{brand} {kind}"):
        return ""
    return f"{brand} {kind}"


async def _store_search(queries: list[str], minp=None, maxp=None, extra: list[str] | None = None,
                        broad: str = "") -> tuple[list[Product], dict[str, str]]:
    """The big stores' own search pages for the request's English words, read with no LLM call (each store's
    product data or its product cards): every product they sell, not only those on the category pages of our price
    list. robots.txt is read first, as for every page we open. Their prices are checked on each product's own page
    before they're shown, like any other offer. `maxp` (a budget with no exact model): the stores that filter by
    price are also asked for the first query within the budget."""
    qs = [q for q in queries if re.search(r"[A-Za-z]", q)][:2]
    if broad and broad.lower() not in {q.lower() for q in qs}:
        # the brand and the kind alone ("Oppo wall charger"): the planned queries carry every detail ("Oppo original
        # 50W SuperVOOC fast charger Egypt") and a store's own search finds nothing for them, while it sells the
        # brand's 45 W one (live 2026-12-22: 0 results; the same words planned shorter found B.TECH's)
        qs.append(broad)
    searches = STORE_SEARCHES.get(market.current().code, [])
    if any(is_beauty(q) for q in qs):
        searches = searches + BEAUTY_SEARCHES.get(market.current().code, [])
    elif any(is_electronics(q) for q in qs):
        searches = searches + ELECTRONICS_SEARCHES.get(market.current().code, [])
    urls = [t.format(q=quote_plus(q)) for q in qs for t in searches]
    if qs:
        urls += _budget_urls(searches, qs[0], minp, maxp)
    urls += [u for u in extra or [] if u not in urls]  # (the preferred stores' search pages: preferred_searches)
    if not urls:
        return [], {}
    t = time.monotonic()
    async with netguard.guarded_client() as client:
        sem = asyncio.Semaphore(4)

        async def fetch(u: str):
            # a big store's own search page lists every product it sells with no LLM call: asked even when its product
            # pages were slow lately (live 2026-11-28: "amazon.eg search: HostSlow" in 5 of 8 searches), with its time
            try:
                return await _fetch_page(client, sem, u, timeout=STORE_SEARCH_DEADLINE - 1, even_slow=True)
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 503):
                    raise
                # a big store answers "busy" now and then (Amazon, live 2026-11-25): once more, a moment later
                await asyncio.sleep(STORE_RETRY_WAIT)
                return await _fetch_page(client, sem, u, timeout=STORE_SEARCH_DEADLINE - 1, even_slow=True)
        pages = await _within(STORE_SEARCH_DEADLINE, [fetch(u) for u in urls])
    out, errors, seen = [], {}, set()
    for url, res in zip(urls, pages):
        if isinstance(res, Exception):
            code = getattr(getattr(res, "response", None), "status_code", None)
            errors[f"{trust.domain(url)} search"] = f"{code}" if code else type(res).__name__
            continue
        products, html = res
        used = _is_used_search(url)
        if used:  # (their page data names one ad out of many; a price far under the others' is a joke or a part)
            products = _without_joke_prices(_without_cheap_parts(await asyncio.to_thread(
                cards_mod.listing_cards, html, trust.store_name(url), url, True) or products))[:MAX_PER_PAGE]
        if not products:
            products = (await asyncio.to_thread(_search_page_cards, html, url))[:MAX_PER_PAGE]
        if not products:  # a store with its own layout: its product cards (app/cards.py), no LLM call
            products = (await asyncio.to_thread(cards_mod.listing_cards, html, trust.store_name(url), url)
                        )[:MAX_PER_PAGE]
        products = [p for p in products if p.in_stock is not False]
        for p in products:
            if p.url and p.url not in seen:
                seen.add(p.url)
                if trust.is_known(p.url):
                    p.store, p.trusted, p.trust_score, p.trust_signals = (trust.store_name(p.url), True, 100,
                                                                          ["متجر مشهور"])
                else:  # a smaller store's own search (app/storesearch.py): the trust its shop earned before
                    p.store, p.trusted = trust.store_name(p.url), False
                    p.trust_score = storesearch.trust_of(trust.domain(p.url)) or MIN_TRUST
                    p.trust_signals = [] if used else ["أسعاره اتأكدت في بحث قبل كده"]
                out.append(p)
    TIMES["store_search"] = round(time.monotonic() - t, 1)
    log.info("stores: %d products from %d search pages in %.1fs, errors=%s", len(out), len(urls),
             time.monotonic() - t, errors)
    return out, errors


# "قريب مني", "في نطاقي", "ايه في نطاق بتاعي": the shopper means where they are, which we don't know
_NEAR_ME = re.compile(r"قريب\w* (?:مني|منى|ليا|عليا|من (?:بيتي|البيت|مكاني|عندي))|جنبي|جمبي|حواليا|(?:في|ف) (?:نطاقي|منطقتي|"
                      r"(?:ال)?(?:نطاق|منطقة|منطقه) (?:بتاعي|بتاعتي))|\bnear(?:by| me)\b", re.I)
NEAR_ME_NONE = "ومعرفش مكانك: اكتبلي منطقتك وأدورلك فيها."
NEAR_ME_LINE = "معرفش مكانك، فالعروض دي مش متأكد إنها قريبة منك. اكتبلي منطقتك وأدورلك فيها."

# weekday (datetime.weekday()) -> its names; "الأحد" only next to "يوم" or "عرض", since the word alone can be a name
_DAYS = [("الاتنين", "monday", "الاتنين|الاثنين"), ("التلات", "tuesday", "التلات|الثلاثاء|التلاتاء"),
         ("الأربع", "wednesday", "الاربع|الاربعاء"), ("الخميس", "thursday", "الخميس"),
         ("الجمعة", "friday", "الجمعة|الجمعه"), ("السبت", "saturday", "السبت"), ("الأحد", "sunday", "الاحد|الحد")]


def _offer_days(title: str) -> list[int]:
    """The weekdays an offer is named after ("Sunday Offer", "عرض يوم الأحد"), as datetime.weekday() numbers."""
    t = re.sub("[أإآ]", "ا", title.lower())
    return [i for i, (_, en, ar) in enumerate(_DAYS)
            if re.search(rf"(?<!black )(?<!cyber )\b{en}s?\b[\w' ]{{0,12}}\b(?:offer|deal|special)|"
                         rf"\b(?:offer|deal|special)s?\b[\w' ]{{0,8}}(?<!black )(?<!cyber )\b{en}|"
                         rf"\b(?:يوم|عرض|عروض) (?:{ar})\b", t)]


def _flag_other_day(picks: list[Product]) -> None:
    """An offer named after another weekday than today's says so on its card (a shopper on a Monday got "Sunday Offer"
    first, 2026-12-28): the store's page doesn't say whether it sells it today."""
    today = datetime.now(ZoneInfo("Africa/Cairo")).weekday()
    for p in picks:
        days = _offer_days(p.title)
        if days and today not in days:
            note = f"العرض ده باسم يوم {_DAYS[days[0]][0]}، اتأكد من المتجر إنه شغال النهارده"
            if note not in (p.note or ""):
                p.note = note + (f". {p.note}" if p.note else "")


async def _branches_first(picks: list[Product], wanted: list[str]) -> tuple[list[Product], str]:
    """The shopper wants a store in a place ("معرض في دمياط او الزقازيق"): the offers of stores with a branch or
    showroom there (read from each store's own pages once, app/places.py) are marked on their card, and the page
    shows them first. The others stay after them: they may deliver there."""
    try:
        known = await asyncio.wait_for(places_mod.branches([p.url for p in picks], HEADERS), PLACES_SECONDS)
    except Exception as e:  # (never holds the answer back)
        log.info("agent: store places not read: %s: %s", type(e).__name__, e)
        return picks, ""
    there = []
    for p in picks:
        if hit := [x for x in wanted if x in known.get(trust.domain(p.url), [])]:
            p.branch = places_mod.label(hit)
            there.append(p)
    where = " أو ".join(wanted)
    if not there:
        return picks, (f"ملقيناش محل من دول متأكدين إن ليه فرع أو معرض في {where} من صفحاته، فدي العروض اللي لقيناها "
                       "(اتأكد من التوصيل لعندك).") if picks else ""
    # (the order stays the agent's, cheapest first: the page shows the stores there first, so "الأرخص" stays true)
    return picks, f"اللي مكتوب عليهم \"فرع في ...\" ليهم فرع أو معرض في {where} حسب موقعهم."


PLACES_SECONDS = 10  # reading the stores' branches for one answer (each store once a month)


async def _woo_read(client: httpx.AsyncClient, url: str, kind: str) -> list[Product] | None:
    """A WooCommerce page's products from the shop's Store API (app/stores/woo.py): a category's products, or the one
    product of a product page. None when the shop doesn't answer as WooCommerce (its page is opened instead)."""
    try:
        if kind == "category":
            api = woo.category_url(url)
        else:
            api = woo.id_url(url)
            if not await fetchers.robots_allows(client, api):
                return None
            r = await client.get(api, headers=HEADERS, timeout=PAGE_TIMEOUT, follow_redirects=True)
            if (pid := woo.product_id(r.text) if r.status_code == 200 else None) is None:
                woo.remember(url, False)
                return None
            api = woo.product_url(url, pid)
        if not await fetchers.robots_allows(client, api):
            return None
        r = await client.get(api, headers=HEADERS, timeout=PAGE_TIMEOUT, follow_redirects=True)
    except (httpx.HTTPError, asyncio.TimeoutError):
        return None
    got = woo.parse(r.text, trust.store_name(url), one=kind == "product") if r.status_code == 200 else None
    woo.remember(url, got is not None)
    return got


SHOP_TRUST_PREFIX = "__shoptrust__:"  # `searches` rows: a shop's real-shop signals read from its home page
SHOP_TRUST_DAYS = 7


SHOP_CURRENCY_HOURS = 24
_SHOP_CURRENCY: dict[str, tuple[str | None, float]] = {}


SHOP_MONEY_UNKNOWN = "unknown"  # the home page didn't open or names no currency: not shown either
SHOP_MONEY_RETRY_HOURS = 1


async def _foreign_shop(client: httpx.AsyncClient, url: str) -> str | None:
    """None only when the shop's home page shows it sells in Egyptian pounds; else the currency it sells in ("EUR"),
    or SHOP_MONEY_UNKNOWN when that can't be told (the page didn't open, robots.txt closes it, it names no currency).
    A Shopify shop's own product data (".js", products.json) carries bare numbers with no currency, so a European
    shop's 44.95 € read as 44.95 EGP (live 2026-12-24: dfvmobile.store belt holsters shown at 25-45 ج.م for "جراب
    بوكو M4 Pro"). A price whose money we can't confirm is never shown as pounds: unknown counts as foreign. Stores we
    know are Egyptian aren't asked; an answer is kept a day per shop, an unknown one an hour."""
    if trust.is_known(url):
        return None
    host = trust.domain(url)
    if (got := _SHOP_CURRENCY.get(host)) and time.time() - got[1] < (
            SHOP_MONEY_RETRY_HOURS if got[0] == SHOP_MONEY_UNKNOWN else SHOP_CURRENCY_HOURS) * 3600:
        return got[0]
    home = f"{urlparse(url).scheme or 'https'}://{urlparse(url).netloc}/"
    cur = SHOP_MONEY_UNKNOWN
    try:
        for page in (home, url):  # (a home page with no currency in it: the offer's own page says it, live 2026-12-27)
            if cur == SHOP_MONEY_UNKNOWN and await fetchers.robots_allows(client, page):
                r = await client.get(page, headers=HEADERS, timeout=PAGE_TIMEOUT, follow_redirects=True)
                if r.status_code == 200:
                    cur = await asyncio.to_thread(extract_mod.shop_currency, r.text) or SHOP_MONEY_UNKNOWN
    except Exception as e:
        log.info("agent: %s home page: %s", host, type(e).__name__)
    local = {a.upper() for a in market.current().currency_aliases} | {market.current().currency.upper()}
    cur = None if cur.upper() in local else cur
    _SHOP_CURRENCY[host] = (cur, time.time())
    if cur:
        log.info("agent: %s sells in %s: its offers are left out", host, cur)
    return cur


async def _shop_trust(client: httpx.AsyncClient, url: str) -> tuple[int, list[str]] | None:
    """A shop's trust (trust.page_signals) when its offers came as data with no page to read the signals from: its
    home page read once a week. None when it can't be read now."""
    home = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
    key = SHOP_TRUST_PREFIX + trust.domain(url)
    if (kept := await asyncio.to_thread(_db_safe, db.cached_search, key, SHOP_TRUST_DAYS * 86400)) is not None:
        return int(kept["score"]), list(kept["signals"])
    try:
        r = await client.get(home, headers=HEADERS, timeout=PAGE_TIMEOUT, follow_redirects=True)
        if r.status_code != 200 or _is_robot_check(r.text):
            return None
        score, signals = await asyncio.to_thread(trust.page_signals, r.text, str(r.url), True)
    except Exception:
        return None
    await asyncio.to_thread(_db_safe, db.save_search, key, market.current().code, {"score": score, "signals": signals})
    return score, signals


async def _web_find(web_queries: list[str], seed: list[dict] | None = None,
                    famous: list[str] | None = None, want: str = "",
                    named: list[str] | None = None) -> tuple[list[Product], dict[str, str]]:
    """`want`: what the shopper asked for, used when the LLM reads a page. Not just the first search query: with
    several brands each query names one, and a page found by another query would look like it has nothing.
    `named`: stores the shopper named ("جوميا أرخص"): each query is also searched on them alone and their pages
    are opened first, so a store the shopper points at isn't crowded out by the others.
    The other shops' group never has a well-known store (trust.FAMOUS_SITES), also one left out of the well-known
    group because we read it ourselves (its pages would take the small shops' places instead)."""
    want = want or web_queries[0]
    focus = " ".join(web_queries)
    t = time.monotonic()
    errors: dict[str, str] = {}
    async with netguard.guarded_client() as client:
        # Two groups searched side by side: famous stores, and every other shop. The judge compares them all.
        blocked = await _blocked_sites()  # sites we couldn't open in earlier searches: don't spend searches on them
        famous = [d for d in famous or trust.FAMOUS_SITES if d not in blocked]
        named = [d for d in named or [] if d not in blocked][:3]
        # the sites we couldn't open lately aren't sent to the search service (they're dropped from its results
        # below): that list changes all day, and as part of the search it made every repeat a new search, never one
        # answered from our cache
        groups = {"famous": dict(include_domains=famous),
                  "other": dict(exclude_domains=list(dict.fromkeys(famous + trust.FAMOUS_SITES + trust.CLASSIFIEDS)))}
        if named:
            groups["named"] = dict(include_domains=named)
        # the well-known group shares one search between many big stores: more results (same cost), so each of
        # them shows up instead of the biggest one taking every slot
        size = {"famous": FAMOUS_RESULTS, "other": OTHER_RESULTS, "named": 8}
        jobs = [(g, websearch.search(client, q, max_results=size[g], **kw)) for q in web_queries for g, kw in groups.items()]
        found = await asyncio.gather(*(j for _, j in jobs), return_exceptions=True)
        TIMES["search"] = round(time.monotonic() - t, 1)
        picked: dict[str, list[str]] = {"named": [], "famous": [], "other": []}
        crawled: dict[str, str] = {}  # page text the search service already has: used when we can't open the page
        hit_titles: dict[str, str] = {}  # the search service's title of each page (a product page: its product)
        text_why: dict[str, str] = {}  # why a text copy needed the LLM (shown by the live check)
        jobs, found = [("check", None)] + jobs, [seed or []] + list(found)  # the plan-check search's hits count too
        for (group, _), res in zip(jobs, found):
            if isinstance(res, Exception):
                errors[f"web search ({group})"] = str(res)[:200]
                continue
            for hit in res:
                u = hit["url"]
                if len(hit.get("content") or "") >= MIN_CRAWLED_TEXT:
                    crawled.setdefault(u, hit["content"])
                if hit.get("title"):
                    hit_titles.setdefault(u, str(hit["title"]))
                if (trust.is_shop_candidate(u) and trust.domain(u) not in blocked
                        and all(u not in lst for lst in picked.values())):
                    if site_skipped(u):
                        errors[trust.domain(u)] = "skipped: didn't open in the last searches"
                        continue
                    big = trust.is_known(u) or any(trust._match(trust.domain(u), d) for d in famous)
                    mine = any(trust._match(trust.domain(u), d) for d in named)
                    picked["named" if mine else "famous" if big else "other"].append(u)
        # Same page budget for each group, alternating, so neither side crowds the other out; the stores the
        # shopper named come first (at most half the pages).
        known, small = _take_turns(picked["famous"]), _take_turns(picked["other"])
        urls = [u for pair in zip(known, small) for u in pair] + known[len(small):] + small[len(known):]
        urls = (_take_turns(picked["named"])[:MAX_PAGES // 2] + urls)[:MAX_PAGES]
        _funnel("found", [u for lst in picked.values() for u in lst])
        _funnel("cut", [u for lst in picked.values() for u in lst if u not in urls])
        log.info("web: %d store pages to open: %s", len(urls), [trust.domain(u) for u in urls])
        _progress(f"لقيت {count_ar(len(urls), 'صفحة')} في {count_ar(len({trust.domain(u) for u in urls}), 'متجر')}، بفتحها وبجمع الأسعار...")
        # every page at once (HOST_PARALLEL per site): with a few at a time, pages queued behind a site that never
        # answers hit the deadline before they were even asked for (live 2026-11-27: Jumia, B.TECH... "TimeoutError")
        sem = asyncio.Semaphore(MAX_PAGES)

        async def open_one(u: str):
            # a Shopify collection page (most small Egyptian shops): its product list as data first, a few KB with
            # each product's stock, instead of a ~400 KB page parsed on the free server's small CPU (live 2026-12-10:
            # shoe shops' pages timed out among all the others, their offers lost)
            if (data_url := shopify.collection_data_url(u)) and await fetchers.robots_allows(client, data_url):
                try:
                    r = await client.get(data_url, headers=HEADERS, timeout=PAGE_TIMEOUT, follow_redirects=True)
                    got = shopify.parse_collection(r.text, u, trust.store_name(u), name_option=False) \
                        if r.status_code == 200 else []
                except httpx.HTTPError:
                    got = []
                if got and (cur := await _foreign_shop(client, u)):
                    return [], ""  # (another money: nothing of it is shown)
                score = (100, ["متجر مشهور"]) if trust.is_known(u) else await _shop_trust(client, u) if got else None
                if got and score is not None:
                    shopify.remember(u)
                    for p in got:
                        p.trusted = trust.is_known(u)
                        p.trust_score, p.trust_signals = score
                    return got[:MAX_PER_PAGE], ""
            if (wk := woo.kind(u)) and (got := await _woo_read(client, u, wk)) is not None:
                # a WooCommerce shop's page (most small furniture and home shops): its products as the shop's own
                # data, not a 250-500 KB page whose price our readers can't tell from the related products' prices
                if not got:  # the shop's data has no price for them ("call us"): no page read or LLM call for it
                    return [], ""
                score = (100, ["متجر مشهور"]) if trust.is_known(u) else await _shop_trust(client, u)
                if score is not None:
                    for p in got:
                        p.trusted = trust.is_known(u)
                        p.trust_score, p.trust_signals = score
                    return got[:MAX_PER_PAGE], ""
            return await _fetch_page(client, sem, u)
        pages = await _within(PAGES_DEADLINE, [open_one(u) for u in urls],
                              more=(KNOWN_PAGES_EXTRA, [trust.is_known(u) for u in urls]))

        products, seen, unread, failed = [], set(), [], []
        unopened: set[str] = set()  # sites neither we nor the reader service could open this time
        timed_out: list[str] = []

        def triage(done=None) -> None:  # CPU work on every page: run in a worker thread, the server keeps answering
            for url, res in (done if done is not None else zip(urls, pages)):
                if isinstance(res, Exception):
                    code = getattr(getattr(res, "response", None), "status_code", None)
                    if done is not None:  # (a second try that failed too: its first error stands)
                        continue
                    errors[trust.domain(url)] = f"{code}" if code else type(res).__name__
                    failed.append(url)
                    if isinstance(res, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)) or code == 429:
                        timed_out.append(url)  # (429: "too many at once", a shop's answer to the whole burst)
                    continue
                try:
                    if done is not None:
                        errors.pop(trust.domain(url), None)
                    page_products, html = res
                    if not page_products and not html:  # read as the shop's data (WooCommerce): no product priced
                        errors[trust.domain(url)] = "no price in its data"
                        continue
                    if not page_products and (cur := extract_mod.foreign_currency(html)):
                        errors[trust.domain(url)] = f"prices in {cur}"  # another country's store: not worth an LLM read
                        continue
                    if not page_products and _is_article(html):
                        errors[trust.domain(url)] = "article page (not a store)"  # news / blog: nothing to buy, no LLM read
                        continue
                    if not page_products and _page_id(url) and (main := extract_mod.main_product(html)):
                        # a clear product page (one product named, one price right by its name): no LLM read. Its price is
                        # still checked on the page before it's shown, like any other
                        page_products = [Product(store=trust.store_name(url), title=main[0], price=main[1], url=url,
                                                 image=extract_mod.page_image(html, url), trusted=trust.is_known(url),
                                                 in_stock=False if extract_mod._page_says_sold_out(
                                                     html, extract_mod._visible_text(html), main[0]) else None)]
                    if not page_products and _page_id(url) and (got := recipes.read(url, html)) \
                            and (name := extract_mod.page_title(html)):
                        # a product page of a store whose layout the LLM already learned (app/recipes.py): its recipe reads
                        # the main product's price, no LLM call (the price is checked again before it's shown)
                        page_products = [Product(store=trust.store_name(url), title=name, price=got[0], url=url,
                                                 image=extract_mod.page_image(html, url), trusted=trust.is_known(url),
                                                 in_stock=got[1])]
                    if not page_products and _page_id(url) and (box := buybox.read(html, url)):
                        # a product page whose buy box (its <h1> and the one price beside it) is clear: no LLM read. The
                        # price is checked again on the live page before it's shown. The store learns from it too
                        _in_thread(recipes.after_clear_read, url, html, box[1])
                        page_products = [Product(store=trust.store_name(url), title=box[0], price=box[1], url=url,
                                                 image=extract_mod.page_image(html, url), trusted=trust.is_known(url),
                                                 in_stock=box[2])]
                    if not page_products and (listed := _listed_products(html, url, f"{want} {focus}")):
                        # a listing page whose product cards show their own name, link and price: read with no LLM call
                        # (each offer's price is still checked on its own page before it's shown)
                        page_products = listed
                    if page_products:
                        _count_read(False)
                    if not page_products:
                        # Little visible text = a JavaScript-only page; a reader service renders it better.
                        if len(re.sub(r"\s+", "", strip_tags(drop_blocks(html, ("script",)), ""))) < 1500:
                            failed.append(url)
                        else:
                            unread.append((url, html))
                    for p in page_products:
                        if (p.url, p.title) not in seen:
                            seen.add((p.url, p.title))
                            products.append(p)
                except Exception as e:  # one odd page (a link like "http://[offer_link]") never ends the whole search
                    log.warning("agent: reading %s failed: %s: %s", url, type(e).__name__, e)
                    errors[trust.domain(url)] = f"page not read ({type(e).__name__})"
        await asyncio.to_thread(triage)
        _funnel("opened", [u for u, res in zip(urls, pages) if not isinstance(res, Exception)])
        ours = {trust.domain(u) for u, res in zip(urls, pages) if not isinstance(res, Exception)}

        TIMES["pages"] = round(time.monotonic() - t - TIMES["search"], 1)
        if unread or failed:
            _progress(f"جمعت {count_ar(len(products), 'سعر')} لحد دلوقتي، وبقرا {count_ar(len(unread) + len(failed), 'صفحة')} كمان...")
        llm_sem = asyncio.Semaphore(LLM_READ_PARALLEL)
        n_read = [0]

        async def read_one(u, h):
            _count_read(True, f"{trust.domain(u)} {'product' if _page_id(u) else 'listing'}"
                        + ("" if "<" in h[:2000] else " (text copy)") + (f": {text_why[u]}" if text_why.get(u) else ""))
            async with llm_sem:
                n_read[0] += 1  # each page goes to a different model first: each has its own per-minute limit
                return await _llm_read_page(u, h, want, spread=n_read[0], focus=focus)

        def collect(batch, results):
            for (url, _), res in zip(batch, results):
                if isinstance(res, NotAStore):
                    errors[trust.domain(url)] = str(res)
                    continue
                if isinstance(res, Exception):
                    errors[trust.domain(url)] = f"LLM read failed: {type(res).__name__}"
                    continue
                for p in res:
                    if (p.url, p.title) not in seen:
                        seen.add((p.url, p.title))
                        products.append(p)

        # Pages without product data in them (e.g. Amazon): the LLM reads the page text itself. This starts
        # right away, while the pages we couldn't open are fetched through a reader service at the same time.
        def worth_reading(pages: list, limit: int) -> list:
            """Well-known stores for this product first, and at most PER_STORE_READS pages per store, so the
            LLM's limited reads cover more stores."""
            pages = sorted(pages, key=lambda x: not any(trust._match(trust.domain(x[0]), d) for d in famous))
            out, per = [], {}
            for u, h in pages:
                d = trust.domain(u)
                if per.get(d, 0) < PER_STORE_READS and len(out) < limit:
                    per[d] = per.get(d, 0) + 1
                    out.append((u, h))
            return out

        first = worth_reading(unread, MAX_LLM_PAGES) if llm.available() else []
        if first:
            log.info("web: LLM reading %s", [trust.domain(u) for u, _ in first])
        first_tasks = [fetchers._owned(asyncio.ensure_future(read_one(u, h))) for u, h in first]
        later: list[tuple[str, str]] = []
        # pages we couldn't open but the search service already crawled: read its copy, no reader service needed
        have = [u for u in failed if u in crawled]
        for u in have:
            errors.pop(trust.domain(u), None)
            later.append((u, crawled[u]))
        failed = [u for u in failed if u not in crawled]
        if have:
            log.info("web: using the search service's copy of %s", [trust.domain(u) for u in have])
        # the smaller shops that only timed out: all pages at once on the free server's small CPU, while they open in
        # 1-4 s alone (live 2026-12-10: mrkotchy, rozks "TimeoutError" in a search, 200 in 1-4 s in the store pages
        # check; Amazon answered with its robot check, so one store was left). One more try each, side by side with
        # the reader service, now that the big pages are done
        again = [u for u in timed_out if not trust.is_known(u)][:RETRY_PAGES]
        retry = fetchers._owned(asyncio.ensure_future(_within(RETRY_DEADLINE, [_fetch_page(client, asyncio.Semaphore(RETRY_PAGES), u,
                                                                           timeout=RETRY_DEADLINE, even_slow=True)
                                                               for u in again]))) if again else None
        if failed and llm.available():
            # the reader service gets part of the reading time and returns what it has by then; the LLM needs the rest
            failed = [u for u, _ in worth_reading([(u, "") for u in failed], MAX_READER_PAGES)]
            # with plenty of offers from the pages that opened, the reader gets a short wait: the paid readers'
            # fresh crawls mostly take longer than the whole wait, and every search waited for them before the judge
            # (live 2026-12-09: "reading" 12.0 s with every page "reader too slow" in 4 of 4 clothes searches)
            texts, why = await fetchers.read_pages(
                client, failed, deadline=READER_DEADLINE if len(products) < READER_ENOUGH else READER_SHORT)
            for u, text in texts.items():
                errors.pop(trust.domain(u), None)
                later.append((u, text))
            for u, reason in why.items():
                errors[trust.domain(u)] = f"{errors.get(trust.domain(u), '')} / {reason}".strip(" /")
                if not reason.endswith("too slow"):  # the reader answered: it can't open it either
                    unopened.add(trust.domain(u))
        if retry is not None:
            got = await retry
            opened = [(u, r) for u, r in zip(again, got) if not isinstance(r, Exception)]
            if opened:
                n = len(products)
                await asyncio.to_thread(triage, opened)
                log.info("web: second try opened %s: %d offers", [trust.domain(u) for u, _ in opened], len(products) - n)
                for u, r in opened:
                    unopened.discard(trust.domain(u))
                    ours.add(trust.domain(u))
        # a product page's text copy that names its product and shows one clear price right after the name: read
        # with no LLM call (live 2026-11-26: nearly every page the LLM still read was such a copy, of noon, Jumia,
        # 2B, Raya...). Its price is checked on the live page before it's shown, like any other
        unclear = []

        def read_copies() -> None:  # CPU work: in a worker thread
            for u, text in later:
                got, why = extract_mod.read_text_copy(text, hit_titles.get(u, "")) if _page_id(u) else (None, "")
                if not got:
                    if not extract_mod.text_prices_anywhere(text):
                        # no price written with the currency anywhere in the copy: nothing an LLM read could give a price
                        # from (and a bare number is a model or a size as often as a price)
                        errors.setdefault(trust.domain(u), "text copy shows no price")
                        continue
                    text_why[u] = why
                    unclear.append((u, text))
                    continue
                _count_read(False)
                p = Product(store=trust.store_name(u), title=got[0], price=got[1], url=u, trusted=trust.is_known(u),
                            in_stock=got[2])
                p.trust_score, p.trust_signals = (100, ["متجر مشهور"]) if p.trusted else trust.page_signals(text, u, False)
                if (p.url, p.title) not in seen:
                    seen.add((p.url, p.title))
                    products.append(p)
        await asyncio.to_thread(read_copies)
        if len(unclear) < len(later):
            log.info("web: %d text copies of product pages read with no LLM call", len(later) - len(unclear))
        later = worth_reading(unclear, max(0, MAX_LLM_READS - len(first)))
        if later:
            log.info("web: LLM reading (via reader) %s", [trust.domain(u) for u, _ in later])
        left = READING_DEADLINE - (time.monotonic() - t - TIMES["search"] - TIMES["pages"])
        later_res = await _within(max(left, 3), [read_one(u, h) for u, h in later])
        # the first batch has been running all along; it gets what's left of the reading time
        left = READING_DEADLINE - (time.monotonic() - t - TIMES["search"] - TIMES["pages"])
        collect(first, await _results(max(left, 1), first_tasks))
        collect(later, later_res)
        TIMES["reading"] = round(time.monotonic() - t - TIMES["search"] - TIMES["pages"], 1)
    _note_unreadable(unopened, {trust.domain(p.url or "") for p in products} | {
        trust.domain(u) for u, res in zip(urls, pages) if not isinstance(res, Exception)})
    await asyncio.to_thread(_remember_sites, urls, products, errors, ours)  # (the database may be far: off the loop)
    log.info("web: %d products from %d pages in %.1fs, failed=%s",
             len(products), len(urls) - len(errors), time.monotonic() - t, list(errors))
    return products, errors


_SLOW = re.compile(r"timeout|too slow|slow|LLM read failed", re.I)


def _take_turns(urls: list[str]) -> list[str]:
    """Order pages so every store gets a turn before any store gets a second page (each store's own pages keep
    the search's order), so the page budget covers more stores."""
    by_store: dict[str, list[str]] = {}
    for u in urls:
        by_store.setdefault(trust.domain(u), []).append(u)
    rounds = max((len(v) for v in by_store.values()), default=0)
    return [v[i] for i in range(rounds) for v in by_store.values() if i < len(v)]


KNOWN_BLOCK_HOURS = 24  # a well-known store that refused us in every search is left out this long, then tried again


def _still_blocked() -> set[str]:
    """db.blocked_sites, but a well-known store only for KNOWN_BLOCK_HOURS after it last refused us."""
    since = time.time() - KNOWN_BLOCK_HOURS * 3600
    return {r["domain"] for r in db.list_blocked() if r["blocked"] and (
        r["last_failed"] > since or not trust.is_known("https://" + r["domain"]))} & db.blocked_sites()


async def _blocked_sites() -> set[str]:
    try:
        return await asyncio.to_thread(_still_blocked)
    except Exception as e:  # the database being down must not stop the search
        log.warning("could not read blocked sites: %s", e)
        return set()


_REFUSES_US = re.compile(r"^(?:401|403|451|RobotsDisallowed|robots\.txt disallows)")


def _refuses_us(why: str) -> bool:
    """How the site answered OUR request (the part before " / ", the reader service's comes after): it refuses us
    (forbidden, or its robots.txt disallows the page), not a slow moment or one missing page."""
    return bool(_REFUSES_US.match((why or "").split(" / ")[0].strip()))


def _remember_sites(urls: list[str], products: list[Product], errors: dict[str, str],
                    ours: set[str] | None = None) -> None:
    """Sites whose pages never open get skipped in later searches (db.blocked_sites); sites that worked are cleared.
    Being slow once (big pages, a busy moment, our own LLM or reader being busy) is not "can't open": it doesn't
    count. A well-known store is skipped only when it refuses us (403, robots.txt) in every search, and only for a
    day (KNOWN_BLOCK_HOURS): until then its pages took the web search's places and page slots of the stores we can
    read, while its offers (from the search service's copies) could never be confirmed on its page, so were never
    shown (live 2026-12-11: 2B and noon had 16 of the 15-25 well-known stores' hits, Raya, Select, Carrefour few).
    `ours`: the sites whose pages WE opened this time (a copy from the search service doesn't count for a
    well-known store: an offer only shows once its own page confirms it)."""
    worked = {trust.domain(p.url) for p in products}
    try:
        for d in {trust.domain(u) for u in urls}:
            why = errors.get(d)
            known = trust.is_known("https://" + d)
            if known and ours is not None and d not in ours and why and _refuses_us(why):
                db.site_failed(d, why)
            elif d in worked and (not known or ours is None or d in ours):
                # (a well-known store's offers read from the search service's copy don't clear it: only its own page
                # opening for us does. Else 2B, refusing every page, was cleared by every search that had a copy)
                db.site_opened(d)
            elif why and why.startswith("prices in ") and not known:
                # (a well-known brand or store has sections for many countries: samsung.com/in is not samsung.com/eg)
                db.site_failed(d, why, now_blocked=True)
            elif why and not _SLOW.search(why.split(" / ")[0]) and not trust.is_known("https://" + d):
                # (the first part is how the site answered US; what follows " / " is the reader service)
                db.site_failed(d, why)
    except Exception as e:  # never let bookkeeping break a search (SQLite or Postgres errors alike)
        log.warning("could not save blocked sites: %s", e)


async def _search_all(queries: list[str]) -> tuple[list[Product], dict[str, str]]:
    """Fallback without a web-search key: the built-in direct store searches."""
    t = time.monotonic()
    async with netguard.guarded_client() as client:
        jobs = [(s, q) for q in queries for s in ALL_STORES]
        results = await asyncio.gather(*(s.search(client, q) for s, q in jobs), return_exceptions=True)
    products, errors, seen = [], {}, set()
    for (store, _), res in zip(jobs, results):
        if isinstance(res, Exception):
            errors[store.name] = f"{type(res).__name__}: {res}"[:200]
            continue
        for p in res:
            if (p.store, p.url, p.title) not in seen:
                seen.add((p.store, p.url, p.title))
                p.trusted, p.trust_score, p.trust_signals = True, 100, ["متجر مشهور"]
                products.append(p)
    log.info("stores: %d products for %s in %.1fs, errors=%s", len(products), queries, time.monotonic() - t, list(errors))
    return products, errors


BUDGET_WORDS = re.compile(
    r"تحت|اقل من|أقل من|مش اكتر من|مش أكتر من|ميزاني|حدود|بحد|لحد|في حدود|اكتر من|أكثر من|فوق|من \d+ ل|جنيه|جنية|ج\.?م|"
    r"حوالي|حوالى|تقريبا|تقريبًا|(?:^|\s)بـ?\s?\d|\d\s*(?:ألف|الف|آلاف|الاف)|"
    r"\begp\b|\ble\b|budget|under|below|less than|max|over|above|between|around|about|\$|£",
    re.I)


def _states_budget(raw: str) -> bool:
    """A price limit counts only if the shopper used price words; '650' alone is usually a model or spec. Amounts in
    words count ("من الف لالفين": live 2026-12-19, the planner's 1000-2000 was dropped as a guess)."""
    return bool(BUDGET_WORDS.search(raw) or BUDGET_WORDS.search(money_words(normalize(raw or ""))))




def _amount(x) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


CHEAPER_WORDS = re.compile(r"[اأإ]رخص|[اأ]قل سعر|[اأ]قل من كد|cheaper|less expensive|lower price", re.I)


def settle_budget(plan: dict, said: str, shown_prices: list[float] | None = None,
                  earlier: tuple[float | None, float | None] = (None, None),
                  newest: str | None = None) -> tuple[float | None, float | None]:
    """The price range a search must keep to, from the planner's reading of the budget (its kind: around / under /
    over / between / cheaper). The LLM understands the words; this applies them the same way every time:
    - kept only when the shopper really stated a budget (price words), wants cheaper than the offers on screen, or
      it is the budget from earlier in the chat (a bare "650" is usually a model or a spec, not a budget);
    - "around X" becomes a band near X, so neither a 70 nor a 10,000 item counts as "in the range of 500";
    - "cheaper" stays under the cheapest offer on screen; a budget from earlier carries on until the shopper drops it.
    Sets plan max_price / min_price / budget_ok and returns (min, max)."""
    lo, hi = _amount(plan.get("min_price")), _amount(plan.get("max_price"))
    kind = str(plan.get("budget_kind") or "").lower().strip()
    w_lo, w_hi, phrases = latest_budget(said)
    if phrases and kind != "cheaper" and not plan.get("budget_cleared"):
        # the budget the shopper wrote, read the same way every time: "تحت 1500" is 1500 at most, never a band the
        # planner made of it (live 2026-12-02: 1,545 shown for "تحت 1500"), "في حدود 30 ألف" the same band always
        if (w_lo, w_hi) != (lo, hi):
            log.info("agent: budget %s-%s as written (planner read %s-%s, %s)", w_lo, w_hi, lo, hi, kind or "-")
        lo, hi, kind = w_lo, w_hi, ""
    earlier = (_amount(earlier[0]), _amount(earlier[1]))
    cheapest = min((p for p in (shown_prices or []) if _amount(p)), default=None)
    if kind == "cheaper" and not CHEAPER_WORDS.search(newest if newest is not None else said):
        # "cheaper than these" needs the shopper to compare with the offers on screen. "عايز حاجة رخيصة مش غالية أوي"
        # while they change the size describes what they want, not a cap under the old (other size) offers (live
        # 2026-12-10: a car cover search capped at 698 = the old cheapest - 1, so nothing fit)
        log.info("agent: no budget from 'cheaper' (the shopper didn't compare with the offers on screen)")
        kind, lo, hi = "", None, None
    if kind == "cheaper" and cheapest:
        hi = hi if hi is not None and hi < cheapest else max(cheapest - 1, 1)
        lo = None
        ok = True
    elif lo is None and hi is None:
        ok = False
    else:
        ok = _states_budget(said) or (lo, hi) == earlier
    if not ok:
        if lo is not None or hi is not None:
            log.info("agent: ignoring budget %s-%s the LLM guessed (no price words in the request)", lo, hi)
        lo, hi = (None, None) if plan.get("budget_cleared") else earlier
        kind = ""
    if kind == "around" and (lo is None or hi is None or lo == hi) and (lo or hi):
        x = hi or lo
        lo, hi = round(x * AROUND_LOW), round(x * AROUND_HIGH)
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    plan["min_price"], plan["max_price"] = lo, hi
    plan["budget_ok"] = lo is not None or hi is not None
    return lo, hi


AROUND_FLOOR = 0.4  # "في حدود 1500" with too few offers in its band: cheaper ones down to 40% of it count too


def _around_floor(plan: dict, products: list[Product], minp, maxp):
    """"Around X" ("في حدود 1500") keeps a band near X (settle_budget). When the band has fewer than MIN_RESULTS of the
    offers found and cheaper ones exist, the band reaches down to AROUND_FLOOR of X: to a shopper "في حدود" is mostly a
    cap, and something a bit cheaper beats an empty answer (live 2026-12-10: "هدية لصاحبي في حدود 1500 جنيه بيحب
    الساعات" judged 4 offers, perfumes and wallets, and answered 0; the watches found cost less than 1,050). The
    answer's budget line shows the wider band."""
    if str(plan.get("budget_kind") or "").lower() != "around" or not (minp and maxp):
        return minp
    floor = round(maxp * AROUND_FLOOR)
    if floor >= minp:
        return minp
    in_band = sum(1 for p in products if minp <= _paid(p) <= maxp)
    below = sum(1 for p in products if floor <= _paid(p) < minp)
    if in_band >= MIN_RESULTS or not below:
        return minp
    log.info("agent: only %d offers in the band %s-%s, %d cheaper: band down to %s", in_band, minp, maxp, below, floor)
    plan["min_price"] = floor
    return floor


def _slug(url: str) -> str:
    """Readable product link path, e.g. '/ar/p/olympic-electric-waterheater-50l-945105411'."""
    path = unquote(urlparse(url).path)
    return path if len(path) > 8 else ""


def _dedupe(products: list[Product]) -> list[Product]:
    """Same item found twice (two searches, or listing + product page): keep one, the one with a real link."""
    seen: dict[tuple, Product] = {}
    for p in products:
        key = (trust.domain(p.url), re.sub(r"\W+", " ", p.title.lower()).strip(), round(_paid(p)))
        if key not in seen or (seen[key].url.count("/") < p.url.count("/")):
            seen[key] = p
    # the same product under a short and a long title in one store (e.g. Amazon's search card vs. its page):
    # same shop, same price, and every word of the short title is in the long one -> keep the long one
    words = {id(p): set(re.findall(r"\w+", p.title.lower())) for p in seen.values()}
    items = list(seen.values())

    def covered(p: Product, q: Product) -> bool:  # p is a shorter title of q
        return (q is not p and trust.domain(q.url) == trust.domain(p.url) and round(_paid(q)) == round(_paid(p))
                and len(words[id(p)]) >= 3 and words[id(p)] <= words[id(q)]
                and (words[id(p)] != words[id(q)] or items.index(q) < items.index(p)))
    items = [p for p in items if not any(covered(p, q) for q in items)]
    # one product page reached in two languages (/ar/..., /en/...) or read twice with different titles (the
    # page's own <title> vs the product name): same shop, same page, same price -> one offer, the plainest title
    # (not two different items at one price on a listing page: those share the URL but both have plain names)
    out: list[Product] = []
    for p in items:
        page = _page_id(p.url)
        twin = next((q for q in out if page and _page_id(q.url) == page and trust.domain(q.url) == trust.domain(p.url)
                     and round(_paid(q)) == round(_paid(p)) and (q.url != p.url or "|" in q.title + p.title)), None)
        if twin is None:
            out.append(p)
        elif _title_noise(p.title) < _title_noise(twin.title):
            out[out.index(twin)] = p
    return out


_ITEM_ID = re.compile(r"(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{8,}|\d{6,}")


def _item_ids(url: str) -> set[str]:
    """The item's own number in its link ("B0HP7V4BF8" in amazon.eg/dp/B0HP7V4BF8 and in .../Refrigerator-SJ-58C-BE/dp/
    B0HP7V4BF8/ref=sr_1_4, "133396148" in jumia's ...-133396148.html): two links of one store sharing it are one item
    (live 2026-12-02: one Sharp fridge twice, its search link and its short link). Only the path: never the query."""
    return set(_ITEM_ID.findall(unquote(urlparse(url).path).lower()))


_LANG_SEGMENT = re.compile(r"^(?:ar|en|eg|ar-eg|en-eg|eg-ar|eg-en|ar_eg|en_eg|egypt-ar|egypt-en)$", re.I)


def _page_id(url: str) -> str:
    """The product page's path without language parts, '' for a home/listing page (too short to tell)."""
    parts = urlparse(url)
    path = "/".join(s for s in unquote(parts.path).lower().split("/") if s and not _LANG_SEGMENT.match(s))
    return path + ("?" + parts.query if parts.query else "") if len(path) > 8 else ""


def _title_noise(title: str) -> tuple[int, int]:
    """Page titles carry ' | site name | slogan' parts; a product name doesn't."""
    return title.count("|"), -len(title)


def _save_debug(name: str, data: dict):
    """Keep the last plan/judge exchange so a surprising result can be explained later."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        (DEBUG_DIR / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _paid(p: Product) -> float:
    return p.coupon_price or p.price


_VARIANT_WORDS = {"pro", "plus", "max", "ultra", "lite", "mini", "fe", "5g", "neo", "prime", "+"}
_SPEC_TOKEN = re.compile(r"^\d+(?:\.\d+)?(?:gb|tb|mah|mp|inch|hz|w|g|ram|rom|mm|cm|\")?$|^\d+(?:gb|tb)/\d+")


def _model_key(title: str, plan: dict | None = None) -> str:
    """Which model the offer is, whatever its color, store or storage: the planner's suggested product it is, or
    the title up to its model number ("Samsung Samsung Galaxy A16 Dual SIM 128GB - Grey" -> "samsung galaxy a16")."""
    for i, name in enumerate((plan or {}).get("suggested_products") or []):
        if _is_product(title, name):
            return f"#{i}"
    words: list[str] = []
    for w in re.findall(r"[a-z0-9+.\"]+", (title or "").lower()):
        if words and w == words[-1]:
            continue  # "Samsung Samsung Galaxy"
        if any(c.isdigit() for c in w):
            if _SPEC_TOKEN.match(w) and words and any(c.isdigit() for c in "".join(words)):
                break  # "128gb" after the model number
            if _SPEC_TOKEN.match(w) and not words:
                continue
            words.append(w)
            break
        words.append(w)
        if len(words) >= 5:
            break
    key = " ".join(words)
    rest = re.findall(r"[a-z0-9+]+", (title or "").lower())
    if words and words[-1] in rest:  # "a16 5g", "14 pro": the variant after the model number counts
        nxt = rest[rest.index(words[-1]) + 1:rest.index(words[-1]) + 2]
        if nxt and nxt[0] in _VARIANT_WORDS:
            key += " " + nxt[0]
    return key


def _wants_variety(plan: dict | None) -> bool:
    """The shopper described a need ("موبايل كاميرته حلوة"), not one product: they came to see their choices."""
    plan = plan or {}
    if plan.get("need_based") or len(plan.get("suggested_products") or []) >= 2:
        return True
    # a kind of product with no brand and no model ("تلاجة كويسة في حدود 20 ألف"): their choice across brands too
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    return bool(str(want.get("kind") or "").strip()) and not any(str(want.get(k) or "").strip() for k in
                                                                    ("brand", "model")) \
        and not plan.get("model_codes")


_LINES = {"galaxy", "redmi", "poco", "airpods", "ipad", "macbook", "pixel", "ideapad", "thinkpad", "pavilion",
          "vivobook", "zenbook", "rog", "legion", "inspiron", "aspire", "nitro", "playstation", "xbox"}


def _drop_unasked_brand(plan: dict, said: str) -> None:
    """The planner sometimes fills the product's brand for a shopper who named none ("تلاجة كويسة" -> Toshiba, read
    as "a good brand"; live 2026-12-02: six Toshiba fridges). A brand counts only when the shopper wrote it; otherwise
    the search and the answer show their choice across brands."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else None
    brand = str((want or {}).get("brand") or "").strip().lower()
    if not brand or not said:
        return
    words = set(english_words(said).split()) | set(re.findall(r"[a-z0-9]+", _fold(said)))
    if brand in words or any(w in words for w in brand.split()) or _fold(brand) in _fold(said) \
            or any(_fold(a) in _fold(said) for a in BRAND_ALIASES.get(brand, ())):
        return
    # a brand, a product line or a model the brand comes with ("ايفون 15" is Apple, "جالاكسي" Samsung): kept
    if words & (BRANDS | _LINES) or any(re.search(r"[a-z]", w) and re.search(r"\d", w) for w in words):
        return
    log.info("agent: brand %r not in the shopper's words: searching every brand", brand)
    plan["product"] = {**want, "brand": None}


def _brand(title: str) -> str:
    """The brand a title names (one of query.BRANDS, as a whole word), or ''."""
    words = re.findall(r"[a-z0-9]+", _fold(title))
    arabic = [AR_WORDS.get(w, "") for w in (title or "").split()]  # "ثلاجة توشيبا" -> "toshiba"
    return next((w for w in words + arabic if w in BRANDS), "") or next(
        (b for b, names in BRAND_ALIASES.items() if b in BRANDS and any(_fold(n) in _fold(title) for n in names)), "")


def _features_wanted(text: str) -> tuple[str, ...]:
    """The features (query.FEATURES) a request names, in its English words."""
    eng = english_words(text or "").lower()
    return tuple(f for f in FEATURES if re.search(rf"\b{re.escape(f)}\b", eng))


FEATURE_SURE_NOTE = "{feat} مكتوبة في وصف المنتج على صفحته"


def _feature_on_page(p: Product, html: str) -> None:
    """An offer the judge kept unsure (its title doesn't say the "no frost" the shopper asked for) whose page's own
    description says it: confirmed, as the shopper would on reading that page (live 2026-12-18: ten El Boghdady
    fridges "محتمل نو فروست" whose pages say "نوفروست"). The page's menus and other products never count."""
    feats = FEATURES_WANTED.get()
    if not (p.unconfirmed and feats and html):
        return
    title = query_fold(p.title or "")
    missing = [f for f in feats if not re.search(FEATURES[f], title)]
    if not missing:
        return
    own = query_fold(extract_mod.own_description(html))
    if all(re.search(FEATURES[f], own) for f in missing):
        p.unconfirmed = False
        p.note = FEATURE_SURE_NOTE.format(feat=" و".join(_FEATURE_NAMES.get(f, f) for f in missing))


# The specs product pages write for their own device (app/devicespecs.py), by page: {} when a page writes none. Kept
# while the server runs (specs don't change like prices), so the price pages' regular checks fill it for the phones and
# laptops we list and a comparison finds them ready; the oldest go first past SPECS_KEPT_MAX (about 1 MB).
_SPECS_KEPT: OrderedDict = OrderedDict()
SPECS_KEPT_MAX = 3000


def _keep_specs(url: str, specs: dict) -> None:
    _SPECS_KEPT[url] = specs
    while len(_SPECS_KEPT) > SPECS_KEPT_MAX:
        _SPECS_KEPT.popitem(last=False)


def specs_of(url: str) -> dict:
    """The specs this page was read to write, {} when it wasn't read or writes none."""
    return _SPECS_KEPT.get(url) or {}


# What each store page last said about its delivery (app/delivery.py): read again with every price check, since the
# days move; a page that no longer says loses it.
_DELIVERY_KEPT: OrderedDict = OrderedDict()


def delivery_of(url: str) -> dict:
    return _DELIVERY_KEPT.get(url) or _shop_delivery(url)


# A Shopify shop's price check reads its small product data, never the page that says when it arrives (Kimo Store
# writes the same days on every product). So two of its product pages are opened a day: what both say alike is the
# shop's own delivery, for all its products; when they differ it's per product and nothing is said.
_SHOP_DELIVERY: dict[str, dict] = {}  # host -> {"day", "pages": {address: what it said}}
SHOP_DELIVERY_PAGES = 2


def _shop_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 3600))


def _shop_delivery(url: str) -> dict:
    kept = _SHOP_DELIVERY.get(trust.domain(url)) or {}
    said = list((kept.get("pages") or {}).values())
    if kept.get("day") != _shop_day() or len(said) < SHOP_DELIVERY_PAGES or any(s != said[0] for s in said):
        return {}
    return said[0]


async def _sample_shop_delivery(client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str) -> None:
    """Opens this product's page for its delivery words, when today's sample of its shop still needs one."""
    kept = _SHOP_DELIVERY.get(trust.domain(url))
    if not kept or kept["day"] != _shop_day():
        kept = _SHOP_DELIVERY[trust.domain(url)] = {"day": _shop_day(), "pages": {}}
    if url in kept["pages"] or len(kept["pages"]) >= SHOP_DELIVERY_PAGES:
        return
    kept["pages"][url] = {}  # (taken now: the shop's other products checked at the same time don't open theirs too)
    try:
        if not await asyncio.wait_for(fetchers.robots_allows(client, url), timeout=PAGE_TIMEOUT):
            return
        async with _host_sem(url), sem:
            r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=PAGE_TIMEOUT)
        if r.status_code == 200:
            kept["pages"][url] = await asyncio.to_thread(delivery.read, r.text)
    except Exception as e:  # never costs the price check
        log.info("agent: delivery of %s: %s", trust.domain(url), type(e).__name__)


def _delivery_on_page(url: str, html: str) -> None:
    try:
        got = delivery.read(html) if html else {}
    except Exception as e:  # never costs the price check
        log.warning("agent: delivery of %s: %s: %s", url, type(e).__name__, e)
        return
    _DELIVERY_KEPT.pop(url, None)
    if got:
        _DELIVERY_KEPT[url] = got
        while len(_DELIVERY_KEPT) > SPECS_KEPT_MAX:
            _DELIVERY_KEPT.popitem(last=False)


def _specs_on_page(url: str, title: str, html: str) -> None:
    """Keeps the specs a device's product page writes (a title with a memory size: phones, tablets, laptops)."""
    if _SPECS_KEPT.get(url) or not html or not _GB.search(title or "") \
            or html.startswith((shopify.LIVE_MARK, woo.LIVE_MARK)):
        return  # (a shop's live data has no words: its own description is read where it arrives, _shop_specs)
    try:
        _keep_specs(url, devicespecs.read(extract_mod.own_description(html), lambda: extract_mod._visible_text(html)))
    except Exception as e:  # never costs the price check
        log.warning("agent: specs of %s: %s: %s", url, type(e).__name__, e)


def _shop_specs(url: str, title: str, text: str) -> None:
    """The same from a Shopify shop's product data (".js"), whose description is the product's own words."""
    try:
        data = json.loads(text)
        words = str(data.get("description") or "") if isinstance(data, dict) else ""
        if not _SPECS_KEPT.get(url) and (_GB.search(title or "") or _GB.search(words)):
            _keep_specs(url, devicespecs.read(words))
    except Exception as e:
        log.info("agent: specs of %s: %s", url, type(e).__name__)


_FEATURE_NAMES = {"no frost": "نو فروست", "inverter": "انفرتر", "gaming": "جيمنج", "automatic": "أوتوماتيك",
                  "wireless": "لاسلكي", "bluetooth": "بلوتوث", "smart": "سمارت"}


def _missing_kinds(picks: list[Product], plan: dict | None) -> list[str]:
    """The kinds of a set or gift (set_kinds) that no offer is, by the kind the judge gave each offer (a word in
    common counts: "perfume gift set" is covered by a "women perfume"). [] with no offers or no set."""
    def words(text: str) -> set[str]:
        return set(re.findall(r"[a-z]{3,}", (text or "").lower())) - _KIND_FILLER

    kinds = set_kinds(plan or {})
    got = [words(p.kind) for p in picks if not p.alternative]
    if not kinds or not any(got):
        return []
    count = {k: sum(bool(words(k) & g) for g in got) for k in kinds if words(k)}
    # none of a kind, or one of a kind beside several of another (live 2026-12-19: 5 perfumes and 1 makeup set for
    # "بتحب الميكب والبرفانات")
    many = max(count.values(), default=0) >= THIN_KIND + 1
    return [k for k, n in count.items() if n == 0 or n < THIN_KIND and many]


_ASKS_NEW = re.compile(r"(?<![\u0600-\u06ff])جديد(?:ه|ة)?(?![\u0600-\u06ff])|\bbrand[\s-]?new\b|\bnew\b", re.I)
OLD_CHECK_PROMPT = """A shopper in Egypt asked for a NEW device. Which of these listings are models no longer made
and sold new today (discontinued years ago, e.g. a 2014 business laptop, a phone several generations back), so they're
used or refurbished whatever the listing says? A model still sold new by big retailers, however cheap or weak, is NOT
one. Listings:
{items}
Reply JSON: {{"old": [ids of the old models only]}}"""


async def _new_only(picks: list[Product], said: str) -> None:
    """The shopper said "جديد": the judge's word on old models isn't left to its one long prompt (live 2026-12-19: a
    2014 Dell Latitude E5540 unmarked for "لابتوب جديد للكلية"). The kept offers it didn't mark go to one short
    question, and an old model gets the used mark and goes after the new ones as an alternative."""
    if not _ASKS_NEW.search(said or "") or _WANTS_USED.search(_fold(said or "")) or not llm.available():
        return
    ask = [p for p in picks if p.condition is None and not _SAYS_NEW_NOTE.search(p.note or "")][:NEW_ONLY_MAX]
    if not ask:
        return
    items = "\n".join(f"{i}. [{p.store}] {p.title[:110]}" for i, p in enumerate(ask))
    try:
        got = await llm.ask_json(OLD_CHECK_PROMPT.format(items=items), timeout=12, prefer="strong", step="judge")
    except Exception as e:  # (never costs the answer)
        log.info("agent: old models check failed: %s", e)
        return
    for i in got.get("old") or [] if isinstance(got, dict) else []:
        if (i := _index(i)) is not None and 0 <= i < len(ask):
            p = ask[i]
            p.condition, p.best_deal, p.alternative = "maybe used", False, True
            _add_note(p, OLD_MODEL_NOTE)


NEW_ONLY_MAX = 15


def _off_set(kind: str, plan: dict) -> bool:
    """The judge's kind for an offer names none of the set's kinds (no word in common but set/gift words, either
    way: "skincare gift set" for makeup and perfume), while it names a kind word of its own."""
    def words(text: str) -> set[str]:
        return {w.replace(" ", "") for w in re.findall(r"[a-z]{3,}(?: up)?", (text or "").lower())} - _KIND_FILLER

    mine, kinds = words(kind), [words(k) for k in set_kinds(plan)]
    return bool(mine) and bool(kinds) and not any(mine & k or any(a in b or b in a for a in mine for b in k)
                                                  for k in kinds)


THIN_KIND = 2  # fewer offers of a kind of a set than this, beside more of another: that kind is looked for again


# words a kind shares with other kinds that say nothing of what it is ("perfume gift set", "makeup gift set")
_KIND_FILLER = {"set", "sets", "gift", "gifts", "kit", "box", "for", "and", "the", "women", "woman", "men", "man",
                "ladies", "kids", "small", "large", "mini"}


def _one_brand(picks: list[Product], plan: dict | None) -> str:
    """The brand (nearly) every offer is (ONE_BRAND_SHARE), when the shopper named none and came to see their
    choice (_wants_variety), else ''."""
    if not picks or not _wants_variety(plan):
        return ""
    brands = [_brand(p.title) for p in picks if not p.alternative] or [""]
    top = max(set(brands), key=brands.count)
    # most of them (live 2026-12-18: 8 of 9 Lattafa for "برفان رجالي في حدود 1500")
    return top if top and brands.count(top) >= max(2, ONE_BRAND_SHARE * len(brands)) else ""


def _named_brands(plan: dict) -> list[str]:
    want = (plan or {}).get("product") or {}
    return [w for w in re.findall(r"[a-z][a-z0-9'&-]{2,}", _fold(str(want.get("brand") or "")))
            if w not in ("and", "or", "the", "any", "brand", "brands")]


def _brand_lines(plan: dict, titles: list[str]) -> set[str]:
    """The brands' product lines, learned from this search's own titles: the word after the brand ("Samsung Galaxy",
    "Apple iPhone", "Nike Air"), so a title that names only the line ("Galaxy S24") still counts as the brand."""
    lines = set()
    for b in _named_brands(plan):
        for t in titles:
            lines |= {w for w in re.findall(rf"\b{re.escape(b)}\s+([a-z]{{3,}})", _fold(t or "")) if not w.isdigit()}
    return lines - {"men", "women", "mens", "womens", "unisex", "kids", "boys", "girls", "original", "new", "for",
                    "with", "the", "and", "shoes", "sneakers", "phone", "smart"}


def _misses_named_brand(p: Product, plan: dict, lines: set[str] | None = None) -> bool:
    """The shopper named the brand(s) (the planner's product brand, e.g. "Adidas / Puma / Nike") and this offer's
    title, all in Latin letters, names none of them, nor the model the planner named, nor is it the brand's own
    shop: a no-name item (live 2026-12-10: a 499 "Men's Casual Chunky Sole Sneakers" for Adidas/Puma/Nike size 46,
    let through by a busy small judge). Arabic titles are left to the judge (brands spelled in Arabic)."""
    want = (plan or {}).get("product") or {}
    brands = _named_brands(plan)
    title = p.title or ""
    if not brands or re.search(r"[\u0600-\u06ff]", title) or not re.search(r"[a-zA-Z]{3}", title):
        return False
    words = set(re.findall(r"[a-z0-9]+", _fold(title))) | set(re.findall(r"[a-z0-9]+", _fold(trust.domain(p.url))))
    folded = _fold(title + " " + trust.domain(p.url)).replace(" ", "")
    named = [w for w in re.findall(r"[a-z0-9]+", _fold(str(want.get("model") or ""))) if len(w) >= 3]
    return not any(b.replace("-", "").replace("'", "") in folded or b in words for b in brands) \
        and not any(w in words for w in named) and not (words & (lines or set())) \
        and not (_brands_in(title) & set(brands))


def _names_any_brand(title: str, brands: list[str]) -> bool:
    """The title names one of these brands (English or the Arabic shoppers write: "نايك", "نايكي")."""
    folded = _fold(title or "")
    if any(re.search(rf"(?<![a-z0-9]){re.escape(b)}(?![a-z0-9])", folded) or names_brand(title or "", b)
           for b in brands) or _brands_in(title or "") & set(brands):
        return True
    # the brand written in Arabic letters ("نايك", "اديداس"): the same consonants. Only the order of what the judge
    # sees depends on it, never what is shown
    sounds = {k for b in brands for k in latin_skeletons(b) if len(k) >= 2}
    return any(ar_skeleton(w) in sounds for w in re.findall(r"[\u0621-\u064a]{4,}", title or ""))


def _brands_in(text: str) -> set[str]:
    """Every brand (query.BRANDS) a text names, in English or Arabic ("جي بي ال", "انكر"), as whole words."""
    words = set(re.findall(r"[a-z0-9]+", _fold(text)))
    got = {w for w in words if w in BRANDS} | {AR_WORDS.get(w, "") for w in re.findall(r"[\u0600-\u06ff]+", text or "")}
    folded = f" {_fold(text)} "
    got |= {b for b, names in BRAND_ALIASES.items() if b in BRANDS and any(
        re.search(rf"(?<![a-z0-9\u0600-\u06ff]){re.escape(_fold(n))}(?![a-z0-9\u0600-\u06ff])", folded) for n in names)}
    return {b for b in got if b in BRANDS}


def _varied(products: list[Product], plan: dict | None, per_model: int) -> list[Product]:
    """For a need, the cheapest `per_model` offers of each model come first (cheapest first), and the other colors
    and stores of a model only after every model had its turn: a list of ten colors of one phone (live 2026-11-28:
    ten Galaxy A16 for "a good camera phone around 15,000") shows no choice at all."""
    if not _wants_variety(plan):
        return products
    first, rest, per = [], [], {}
    for p in sorted(products, key=_paid):
        k = _model_key(p.title, plan)
        per[k] = per.get(k, 0) + 1
        (first if per[k] <= per_model else rest).append(p)
    return _top_first(first, plan) + rest if plan and plan.get("wants_best") else first + rest


def _top_first(products: list[Product], plan: dict | None) -> list[Product]:
    """For "أحسن موبايل من 20 لـ 40 ألف": the models the market sells in the top of the budget first, each by its
    cheapest offer (a dear storage of a cheap phone doesn't make it one). Cheapest first, the places ran out before
    the strongest phones (live 2026-12-23: a Poco X8 Pro at 39,990 in one answer and not in the next)."""
    low: dict[str, float] = {}
    for p in products:
        k = _model_key(p.title, plan)
        low[k] = min(low.get(k, _paid(p)), _paid(p))
    return sorted(products, key=lambda p: (-low[_model_key(p.title, plan)], _paid(p)))


def _candidates(pool: list[Product], plan: dict | None = None) -> list[Product]:
    """What the judge sees, cheapest first: each store's PER_STORE_FIRST cheapest and every discounted offer get
    in before the remaining places go to the cheapest of the rest. One store's long listing page then can't fill
    every place, and a product that only one store sells still gets all the places it needs."""
    brands = _named_brands(plan or {})
    if brands:
        # the shopper named the brand: its offers get the places first, then the rest (cheapest first in each). By
        # price alone, cheap no-name and other-brand shoes filled all 50 places and every Nike on Jumia's Nike page
        # (3,000+) was left out (live 2026-12-14: "كوتشي نايكي مقاس 43", 0-1 results)
        named = [p for p in pool if _names_any_brand(p.title, brands)]
        if named:
            got = _candidates(named, {**(plan or {}), "product": {}})
            have = {id(p) for p in got}
            rest = _candidates([p for p in pool if id(p) not in have], {**(plan or {}), "product": {}})
            return got + rest[:max(0, MAX_CANDIDATES - len(got))]
    pool = _varied(sorted(pool, key=_paid), plan, PER_MODEL_FIRST)  # for a need, every model gets its places
    first, per = [], {}
    for p in pool:
        if p.discount_pct or is_preferred(p.url) or per.get(p.store, 0) < PER_STORE_FIRST:
            per[p.store] = per.get(p.store, 0) + 1
            first.append(p)
    first = first[:MAX_CANDIDATES]
    taken = {id(p) for p in first}
    rest = [p for p in pool if id(p) not in taken][:MAX_CANDIDATES - len(first)]
    return sorted(first + rest, key=_paid)




def _show_order(picks: list[Product]) -> list[Product]:
    """Cheapest first: a shopper reads the list as sorted by price (live 2026-11-28: discounts moved ahead and
    one store's run broken up looked like an unsorted list). A discount, a size to check... show as badges. Only
    alternatives (another model than the one asked for) come after every exact offer, cheapest first among them.
    For a need, a gift or a set the judge ranked (fit_rank), best fit first instead (the page says "الأنسب" and has a
    "cheapest" sort): the cheapest trinket isn't what a gift needs (mahdy, 2026-12-02)."""
    if any(p.fit_rank is not None for p in picks if not p.alternative):
        return _fit_order(picks)
    return sorted(picks, key=lambda p: (p.alternative, p.variant in NARROWER_LABELS, _doubtful(p), _link_says_other(p),
                                        _size_unsure(p), _paid(p)))


def _size_unsure(p: Product) -> bool:
    """A size/color was asked for and this offer's page didn't say it has it."""
    return bool(p.option) and p.option_ok is not True


def _unsure(p: Product) -> str:
    """What the offer's own card still asks the shopper to check ('' when nothing): the cheapest-price line never
    names such an offer as the cheapest confirmed one (live 2026-12-09: "cheapest checked price 600" was a card
    marked as a doubtful model, and the first card's size wasn't confirmed)."""
    if p.seller_ad:  # (used, and its card says so: never "check it's new")
        return "إن الإعلان لسه ساري"
    if p.suspect:
        return "إنه أصلي وجديد"
    if _doubtful(p):
        return "حالته (جديد ولا مستعمل)"
    if p.unconfirmed:
        return "الموديل"
    if _size_unsure(p):
        return "المقاس" if re.search(r"مقاس|size", p.option or "", re.I) else str(p.option)
    return ""


def _doubtful(p: Product) -> bool:
    """It may not be genuine or new (a copy, a price far under the others, a shop that sells used goods and doesn't
    say this one is new): after the offers that aren't, whatever its price (live 2026-12-07: a 103 EGP cream marked
    "may be a copy" was the first result, a pressure cooker the same)."""
    return p.suspect or p.condition in DOUBT_CONDITIONS


def _link_says_other(p: Product) -> bool:
    """The store's link names another bottle than its title (_perfume_line_up): after the ones that agree, whatever
    its price (live 2026-12-06: Jumia's "Dior Sauvage - EDT" at /eau-sauvage-edt-... first for "ديور سوفاج")."""
    return bool(p.note) and LINK_SAYS_OTHER_NOTE in p.note


def _fit_order(picks: list[Product]) -> list[Product]:
    """Best fit first by the judge's ranks; for a set of kinds, the kinds take turns (tie, pocket square, belt, tie,
    ...) so the first screen shows the whole set. Offers with no rank (shown before the judge) follow cheapest first,
    then narrower kinds and alternatives as usual."""
    main = [p for p in picks if not p.alternative and p.variant not in NARROWER_LABELS and not _doubtful(p)]
    # an offer whose page confirmed the asked size comes before one whose page didn't say (live 2026-12-09: the
    # first card of a jacket in XL said "check the size")
    # (and one the judge was sure of before one whose title left a feature asked for unsaid: live 2026-12-18, ten
    # "محتمل نو فروست" fridges among the sure ones)
    ranked = sorted((p for p in main if p.fit_rank is not None),
                    key=lambda p: (_size_unsure(p), bool(p.unconfirmed), p.fit_rank, _paid(p)))
    by_kind: dict[str, list[Product]] = {}
    for p in ranked:
        by_kind.setdefault(p.kind or "", []).append(p)
    turns = []
    for i in range(max((len(v) for v in by_kind.values()), default=0)):
        turns += [v[i] for v in by_kind.values() if i < len(v)]
    rest = sorted((p for p in picks if not any(p is q for q in turns)),
                  key=lambda p: (p.alternative, p.variant in NARROWER_LABELS, _doubtful(p), _size_unsure(p), _paid(p)))
    return turns + rest


def fit_order(plan: dict | None) -> bool:
    """The shopper described a need, a gift or a set (not one product they named): the list shows what fits them
    best first, as the judge ranks it, not the cheapest first."""
    plan = plan or {}
    return bool(plan.get("need_based") or set_kinds(plan))


OTHER_KIND_LABEL = "نوع تاني"  # the judge kept another kind than the one named (a sunscreen for a moisturizer)
# a sample, decant ("تقسيمة") or mini size of a product sold full size, the shopper asking for no small size (live
# 2026-12-14: three decants of one Lattafa perfume were the first cards for "برفانات لطافة أصلية")
SMALL_SIZE_LABEL = "عبوة صغيرة / تقسيمة"
NARROWER_LABELS = {label for _, label in SUBTYPES} | FORM_LABELS | {CABLE_LABEL} | {OTHER_KIND_LABEL, SMALL_SIZE_LABEL}
OLD_MODEL_NOTE = "موديل قديم بقاله سنين مش بيتصنع جديد، فغالبًا مستعمل أو متجدد: اتأكد من حالته قبل الشراء"
COPY_NOTE = "ممكن ميكونش أصلي، اتأكد من المتجر قبل الشراء"


def _judge_flags(p: Product, v: dict) -> None:
    """What the judge said of a kept offer besides fitting: it may not be genuine ("copy"), or it's another kind of
    product than the one named ("other"). Both go after the plain offers (_show_order)."""
    if v.get("copy"):
        p.suspect, p.best_deal = True, False
        if not p.note or "أصلي" not in p.note:
            _add_note(p, COPY_NOTE)
    if v.get("other") and not p.variant:
        p.variant, p.best_deal = OTHER_KIND_LABEL, False
    own = (v.get("note") or p.note or "").replace(OLD_MODEL_NOTE, "")
    if p.condition is None and (said := _title_condition(p.title)):  # (never "maybe" when the title itself says it:
        # live 2026-12-29, "Apple Used iPhone 15" had the badge "check it's new" for "ايفون 15 مستعمل")
        p.condition, p.best_deal = said, False
    if v.get("old") and p.condition is None and not _SAYS_NEW_NOTE.search(own):
        # an old device model sold today: most likely used or refurbished (never when the judge's own note calls it
        # new: live 2026-12-19, "لابتوب جديد ببروسيسور سيليرون" at B.TECH marked old, after the used Latitudes)
        p.condition, p.best_deal = "maybe used", False
        _add_note(p, OLD_MODEL_NOTE)
    if p.condition is None and _SAYS_USED_NOTE.search(own):  # the judge's own note says used or refurbished (live
        # 2026-12-19: "حالة استيراد (مجدد)" on the first card, unmarked, the best deal)
        p.condition, p.best_deal = "maybe used", False
    if v.get("small") and not p.variant:  # a decant or a sample of the product: after the full-size ones
        p.variant, p.best_deal = SMALL_SIZE_LABEL, False
def _without_guessed_feet(note, title: str):
    """A fridge's liters turned into feet by the judge ("338 لتر يعني حوالي 12 قدم", live 2026-12-19): feet in Egypt
    aren't liters / 28, so a feet figure the title doesn't give goes from the note."""
    if not note or not isinstance(note, str) or re.search(r"قدم|\bft\b|feet", title or "", re.I):
        return note
    out = re.sub(r"\s*[(،,-]?\s*(?:يعني\s*|تقريب[اًا]?\s*|حوالي\s*|حوالى\s*|~\s*)+\d+(?:\.\d+)?\s*قدم\s*\)?", "", note)
    return re.sub(r"\s{2,}", " ", out).strip() or None


def _without_unsaid_amounts(note, title: str, said: str):
    """A judge's note naming an amount neither the shopper nor the title gave ("اتأكد إن وزن التحمل 20 كيلو أو أكتر",
    live 2026-12-20, from the planner's own guess for "لابي تقيل") loses that clause: a number the shopper never said
    reads as theirs. Nothing is cut when we don't know what the shopper said."""
    if not note or not isinstance(note, str) or not said:
        return note
    have = _said_numbers(f"{said} {title or ''}")
    parts = re.split(r"(?<=[،,.؛])\s*|\s+(?=بس\s|لكن\s)", note)
    keep = [x for x in parts if not any(_num(m.group(1)) not in have for m in _AMOUNT.finditer(_fold(x)))]
    if len(keep) == len(parts):
        return note
    out = re.sub(r"\s*[،,؛]\s*$", "", " ".join(keep).strip())
    return out or None


_SAYS_USED_NOTE = re.compile(r"(?<!مش )(?<!غير )(?<![\u0600-\u06ff])(?:مستعمل|مجدد|متجدد|ريفربش)|\brefurbished\b|"
                             r"\bused\b|\brenewed\b|\bpre-?owned\b", re.I)
_SAYS_NEW_NOTE = re.compile(r"(?<!مش )(?<!غير )(?<!مش هو )(?<![\u0600-\u06ff])جديد(?!\s*(?:لنج|زي))|\bbrand[\s-]?new\b", re.I)
OTHER_MODEL_NOTE = "بديل: موديل تاني غير اللي طلبته"


OTHER_FRIDGE_SIZE_NOTE = "بديل: مقاسه مختلف عن {want} اللي طلبته"


def _fridge_size_off(title: str, eng: str) -> str:
    """The feet or liters asked ("14 ft") when this title gives the size the other way and it's well off, else ''."""
    for n, u in wanted_sizes(eng):
        if not shows_size(title, n, u) and about_size(title, n, u) is False:
            return f"{n} {'قدم' if u == 'ft' else 'لتر'}"
    return ""


def _label_other_models(picks: list[Product], request: str) -> list[Product]:
    """The shopper named a model code ("Samsung Galaxy A15") and an offer is another one ("A16", "A07"), whatever let
    it through (a judge's slip, a near title in our price list): it stays, marked as an alternative, so it never reads
    as the model they asked for (live 2026-12-01: A16/A07 shown as if they were the A15). Every path, any product.
    Only codes with a letter: a number alone may be a size ("مقاس 46", "16 قدم"), which the judge reads better."""
    for p in picks:  # a narrower kind they didn't name (hand cream for "كريم مرطب"): labelled, after the plain ones
        if not p.variant and (label := narrower_kind(p.title, request or "") or other_form(p.title, request or "")
                              or only_a_cable(p.title, request or "")
                              or kind_from_twin(p.title, SEEN_TITLES.get() or [], request or "")):
            p.variant = label
            p.best_deal = p.best_deal and label not in FORM_LABELS and label != CABLE_LABEL
    eng = english_words(_without_budget(request or ""))
    for p in picks if eng else []:
        if other_variant(p.title, eng, codes_only=True):
            _mark_other_model(p)
        elif not p.alternative and (off := _fridge_size_off(p.title, eng)):
            # a fridge whose liters are well off the feet asked (or the other way), whatever let it through (live
            # 2026-12-06: 411-463 liter fridges among the "14 قدم" ones): after them, saying so
            p.alternative, p.best_deal = True, False
            _add_note(p, OTHER_FRIDGE_SIZE_NOTE.format(want=off))
        elif not p.other_size and (got := _storage_alternative(p.title, eng)):
            # the very model in another storage, whatever let it through (live 2026-12-06: "Galaxy A15 128GB"
            # showed two A15 "256GGB" as the best deal): an alternative, after the storage they asked for
            _mark_other_size(p, got, eng)
        elif not p.alternative and p.option_ok is not True and (off := _size_off(p.title, eng)):
            # a size or storage the shopper wrote in their own words, no model named (live 2026-12-07: "موبايل 256
            # جيجا بكاميرا كويسة تحت 15000" showed 64 and 128 GB phones first): one whose name says another is an
            # alternative, after the ones of that size, saying so (its page wasn't seen to offer that size)
            want, got = off
            p.alternative, p.best_deal = True, False
            if got:
                p.variant = got
            _add_note(p, (OTHER_STORAGE_NOTE.format(got=got, want=want) if got
                          else OTHER_SIZE_ANY_NOTE.format(want=want)))
    _label_doubtful(picks, request)
    # an alternative is the same kind of product in another model or size, never a narrower kind as well (live
    # 2026-12-19: kids' and half-automatic washers as the alternatives for "غسالة أوتوماتيك 8 كيلو"): those go, even
    # from the screen and even when nothing else is left (a wrong kind is worse than a card going away or an empty
    # answer, which says so and looks in other stores: live, "أرخص شوية" showed only kids' and half washers)
    said = SHOPPER_SAID.get()
    off = [p for p in picks if p.alternative and p.variant in SUBTYPE_LABELS or ruled_out_kind(p.variant, request)
           or said and ruled_out_kind(subtype_of(p.title) or p.variant, said)]
    if off:
        log.info("agent: %d alternatives of a narrower kind dropped", len(off))
        picks[:] = [p for p in picks if not any(p is q for q in off)]
    return picks


SUBTYPE_LABELS = {label for _, label in SUBTYPES}
OTHER_STORAGE_NOTE = "بديل: سعته {got} أقل من {want} اللي طلبتها"
OTHER_SIZE_ANY_NOTE = "بديل: مقاسه مش {want} اللي طلبته"
_UNIT_AR = {"inch": "بوصة", "kg": "كيلو", "gb": "جيجا", "tb": "تيرا", "hp": "حصان", "ml": "مل", "gram": "جرام",
            "w": "وات"}


def _size_off(title: str, eng: str) -> tuple[str, str | None] | None:
    """The size the request names (english_words output, any product: "256 gb", "55 inch", "10 kg") when this title
    names another one in that unit: (the size asked in Arabic, the title's storage or None). Storage (32 GB and up)
    counts as fitting when the title's is that much or more (512 GB for "256 جيجا" is more of what they asked).
    A title naming no size in that unit says nothing (None), and neither do a few GB (memory: "8GB RAM 256GB" names
    both), nor a fridge's feet or liters (_fridge_size_off reads those)."""
    for n, u in wanted_sizes(eng):
        if u not in _UNIT_AR or shows_size(title, n, u):
            continue
        want = f"{n} {_UNIT_AR[u]}"
        if u in ("gb", "tb"):
            asked = float(n) * (1024 if u == "tb" else 1)
            got = _storage_of(title)
            if asked < 32 or not got:
                continue
            if float(got[:-2]) * (1024 if got.endswith("TB") else 1) < asked:
                return want, got
            continue
        if names_a_size(title, u):
            return want, None
        # a washer's kilos written as liters by the store (B.TECH: "Fresh Top Load washing Machine , 6 Liter" for
        # "7 كيلو", live 2026-12-19 shown as the best deal): another small number in liters is another size
        if u == "kg" and (m := re.search(r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*-?\s*(?:liters?|litres?|لتر)", title, re.I)) \
                and float(m.group(1)) != float(n):
            return want, None
    return None


SECONDHAND = {"used", "refurbished", "open box", "maybe used"}  # (Product.condition) not sold as new
DOUBT_CONDITIONS = {"maybe used"}  # (Product.condition) a shop that sells used goods, this offer not said to be new
USED_SHOP_NOTE = "المتجر ده بيبيع مستعمل ومجدد كمان، واسم المنتج مش مكتوب فيه إنه جديد: اتأكد من حالته قبل الشراء"
_WANTS_USED = re.compile(r"مستعمل|(?<![\u0600-\u06ff])مجدد|ريفربش|كسر\s*(?:ال)?زيرو|استعمال\s+(?:خارج|بره|برا)|"
                         r"\bused\s+(?!for\b|to\b)\w|second[\s-]?hand|refurb|renewed|pre-?owned|open\s*-?box|"
                         r"اوبن\s*بوكس", re.I)
_SAYS_NEW = re.compile(r"\bbrand[\s-]?new\b|\bnew\b|(?<![\u0600-\u06ff])جديد|متبرشم|\bsealed\b", re.I)


def _title_condition(title: str) -> str | None:
    """The condition a product's own name gives ("Renewed", "Refurbished", "مستعمل", "open box"), None when none."""
    if not (said := _WANTS_USED.search(_fold(title or ""))):
        return None
    return ("open box" if re.search(r"open|اوبن", said.group(), re.I) else
            "refurbished" if re.search(r"refurb|renewed|مجدد|ريفربش", said.group(), re.I) else "used")


def _label_doubtful(picks: list[Product], request: str) -> list[Product]:
    """Offers that may not be genuine or new, on every path (judged or not): a shop whose pages speak of copies is
    marked like a judge's "may be a copy"; a used / refurbished / open-box offer the shopper didn't ask for is an
    alternative (after the new ones, its badge saying so); and a shop that sells used goods (trust.sells_used, live
    audit 2026-12-06: 4 of 5 "تحت 20000" laptops from one, all shown as new) whose offer doesn't say new is marked
    "check it's new" and goes after the others. Never dropped: the shopper sees it, labelled."""
    used_ok = bool(_WANTS_USED.search(_fold(request or "")))
    for p in picks:
        if not p.suspect and trust.looks_copy(p.trust_signals):
            p.suspect, p.best_deal = True, False
            _add_note(p, COPY_NOTE)
        if p.condition in (None, *DOUBT_CONDITIONS):  # its title says so: the card's badge says it too
            p.condition = _title_condition(p.title) or p.condition
        if used_ok:
            continue
        if p.condition in ("used", "refurbished", "open box"):
            p.alternative, p.best_deal = True, False
        elif p.condition is None and trust.sells_used(p.trust_signals) \
                and not _SAYS_NEW.search(f"{_fold(p.title)} {_link_words(p.url).lower()}"):
            p.condition, p.best_deal = "maybe used", False
            _add_note(p, USED_SHOP_NOTE)
    return picks


NEAR_SIZE_UNDER = 4  # fewer exact offers than this: the brand and kind asked for whose title gives no size join them
UNSURE_SIZE_NOTE = "قريب من طلبك: المقاس مش مكتوب في اسمه، اتأكد منه في صفحة المتجر"


def _without_cheap_parts(offers: list[Product]) -> list[Product]:
    """Offers far under the middle price of the others (under a quarter) are a part or an accessory sharing the
    product's words, whatever their title says (live 2026-12-02: fridge shelves at 300 and a bottle barrier at 490
    among 20,000-37,000 fridges)."""
    if len(offers) < 3:
        return offers
    mid = sorted(_paid(p) for p in offers)[len(offers) // 2]
    return [p for p in offers if _paid(p) >= mid / 4]


def _without_joke_prices(ads_found: list[Product]) -> list[Product]:
    """Sellers' ads at over four times the middle price of the others aren't for sale at it (live 2026-12-27: an S22
    Ultra at 111,111 among ones at 19,000-23,000): the seller wants a call or a swap."""
    if len(ads_found) < 3:
        return ads_found
    mid = sorted(_paid(p) for p in ads_found)[(len(ads_found) - 1) // 2]
    return [p for p in ads_found if _paid(p) <= mid * 4]


def _mark_unsure_size(p: Product) -> Product:
    p.alternative = True
    p.best_deal = False
    p.note = UNSURE_SIZE_NOTE + (f". {p.note}" if p.note and UNSURE_SIZE_NOTE not in p.note else "")
    return p


def _heard_first(picks: list[Product], raw: str, fits=None) -> tuple[list[Product], list[str]]:
    """With no model to translate them, the Arabic names in the request we don't know ("ديور سوفاج", "بلو دي شانيل")
    are heard in the titles (query.heard_name): when some offers say a name, the others go. A word no title says
    ("كويسة") changes nothing. `fits(p)`: only offers that are what was asked count as saying it (a name "heard"
    only in offers the word checks reject would leave nothing). Returns (offers, the Latin names heard)."""
    heard = []
    for name in unknown_names(raw):
        hits = [(p, n) for p in picks if (fits is None or fits(p)) and (n := heard_name(p.title, name))]
        if hits:
            picks = [p for p, _ in hits]
            heard.append(max({n for _, n in hits}, key=[n for _, n in hits].count))
    return picks, heard


PERFUME_KINDS = ("perfume", "fragrance", "cologne", "parfum", "eau de", "عطر", "برفان")
MIXED_CONCENTRATIONS = (" النتايج فيها {kinds} لنفس البرفان، ودول مختلفين في الثبات والسعر: النوع مكتوب على كل عرض.")
# the shopper named no concentration and the stores sell it as several: the one most stores sell comes first, the
# others below it as another version of the same perfume (live 2026-12-02 evening: "ديور سوفاج 100 مل" showed an
# EDP at 11,300 among the EDTs, which read as an odd price for the same bottle)
MAIN_CONCENTRATION = (" معروض الأول الـ {main} عشان ده اللي أغلب المتاجر بتبيعه، وتحته الـ {others} كنوع تاني لنفس "
                      "البرفان (مختلف في الثبات والسعر). لو عايز نوع معين اكتبه، مثلاً \"{example}\".")
CONCENTRATION_ASK = {"edp": "او دو بارفان", "edt": "او دو تواليت", "edc": "او دو كولون", "parfum": "بارفان"}
OTHER_VERSION_NOTE = "نفس البرفان بس {got} مش {main}: نوع تاني، مختلف في الثبات والسعر"
UNNAMED_CONCENTRATION_NOTE = "اسمه على المتجر مش مكتوب فيه النوع ({kinds})، اتأكد منه في صفحة المتجر قبل الشراء"
LINK_SAYS_OTHER_NOTE = ("الاسم في رابط المنتج على المتجر مختلف عن عنوانه (ممكن يكون إصدار أو نوع تاني)، "
                        "اتأكد من اسم الزجاجة في صفحة المتجر قبل الشراء")


def _add_note(p: Product, note: str) -> None:
    if note not in (p.note or ""):
        p.note = note + (f". {p.note}" if p.note else "")


def _link_words(url: str) -> str:
    """The words of a product link's path ("/ar/eau-sauvage-edt-for-men-100ml-dior-mpg41781.html")."""
    path = urlparse(url or "").path
    return re.sub(r"\.html?$|[-_/+]+", " ", path).strip()


def _perfume_line_up(picks: list[Product], request: str, plan: dict | None = None,
                     shown: list[Product] | None = None) -> tuple[list[Product], str]:
    """A perfume request: offers of another edition or line ("Eau Sauvage" for "Sauvage", its Elixir), another
    concentration than the one named (EDP for "او دو تواليت") or another bottle size go, whatever let them through;
    every offer whose title says its concentration shows it on its card.
    No concentration named and the stores sell several: the one most of the offers are (then the cheaper one) is the
    answer, the others stay below it as another version of the same perfume (alternatives), offers whose title names
    none say so, and the note says which one comes first. An offer whose link names another line or concentration
    than its title is never the best deal and says so. `shown`: offers already on screen (the "more stores" search),
    counted when choosing the main concentration. Returns (offers, note)."""
    plan = plan or {}
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = str(product.get("kind") or "").lower()
    # the shopper's words, plus the planner's English name of the product (Arabic names like "سوفاج" we don't know)
    terms = " ".join([english_words(without_budget(request or ""))]
                     + [str(q) for q in (plan.get("queries") or [])[:1]]
                     + [str(product.get(k) or "") for k in ("brand", "model")]
                     # with no plan (no model), the Arabic name heard in the titles: "سوفاج" is "sauvage"
                     + [heard_name(p.title, n) or "" for n in unknown_names(request or "") for p in picks]).lower()
    # (an answer saved without its plan: the offers themselves say they're perfumes)
    titled = sum("perfume" in kinds_in(p.title) for p in picks)
    if not (is_perfume(terms) or any(w in kind for w in PERFUME_KINDS) or picks and titled * 2 > len(picks)):
        return picks, ""
    terms = terms if is_perfume(terms) else terms + " perfume"
    said = english_words(without_budget(request or ""))  # a concentration or size only the shopper's own words set
    sizes = [n for n, u in wanted_sizes(said) if u == "ml"]
    out = []
    for p in picks:
        title_ml = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*ml(?![a-z])", _fold(p.title))
        # a tester or a copy ("inspired by") isn't the perfume named, whatever kept it (live 2026-12-02: a
        # "Sauvage 100ML (Tester)" kept by the judge with a note, first in the list as the cheapest)
        why = (copy_or_tester(p.title, terms) or ("edition" if other_edition(p.title, terms)
               else "concentration" if other_concentration(p.title, said + " perfume")
               else "size" if sizes and title_ml and not set(sizes) & set(title_ml) else None))
        if why and (not p.alternative or p.other_version):  # (another version shown below: not when one is named)
            log.info("agent: perfume %s left out (%s): %s", p.store, why, p.title[:80])
            continue
        if c := concentration(p.title):
            p.variant = CONCENTRATION_LABEL[c]
        # the store's own link names another line or concentration than its title (live 2026-12-02: Jumia's
        # "Dior Sauvage - EDT" at /eau-sauvage-edt-...): which bottle it is can't be told from here
        link = _link_words(p.url)
        lc = concentration(link)
        if other_edition(link, terms) and not other_edition(p.title, terms) or lc and c and lc != c:
            p.best_deal = False  # (shown after the bottles whose title and link agree: _show_order)
            _add_note(p, LINK_SAYS_OTHER_NOTE)
        out.append(p)
    if asked := concentration(said):
        for p in out:
            if not concentration(p.title) and not p.alternative:  # may be the one asked for or not
                p.best_deal = False
                _add_note(p, UNNAMED_CONCENTRATION_NOTE.format(kinds=f"{CONCENTRATION_LABEL[asked]} ولا نوع تاني"))
        kinds = sorted({p.variant for p in out if p.variant})
        return out, MIXED_CONCENTRATIONS.format(kinds=" و".join(kinds)) if len(kinds) > 1 else ""
    # no concentration named: the one most offers are is the answer, the others another version below it
    pool = [p for p in (shown or []) + out if not p.alternative or p.other_version]
    count: dict[str, list[float]] = {}
    for p in pool:
        if c := concentration(p.title):
            count.setdefault(c, []).append(_paid(p))
    if len(count) < 2:
        return out, ""
    main = max(count, key=lambda c: (len(count[c]), -min(count[c])))
    label = CONCENTRATION_LABEL[main]
    others = sorted(CONCENTRATION_LABEL[c] for c in count if c != main)
    for p in out:
        c = concentration(p.title)
        if c and c != main and (not p.alternative or p.other_version):
            p.alternative = p.other_version = True
            p.best_deal = False
            _add_note(p, OTHER_VERSION_NOTE.format(got=CONCENTRATION_LABEL[c], main=label))
        elif not c and not p.alternative:
            p.best_deal = False  # may be either: never "the best deal" next to offers that say what they are
            _add_note(p, UNNAMED_CONCENTRATION_NOTE.format(kinds=" ولا ".join([label] + others)))
    second = max((c for c in count if c != main), key=lambda c: (len(count[c]), -min(count[c])))
    note = MAIN_CONCENTRATION.format(main=label, others=" و".join(others),
                                     example=f"{(request or '').strip()} {CONCENTRATION_ASK[second]}".strip())
    return out, note


OTHER_SIZE_NOTE = "بديل: نفس الموديل بس سعة {got} مش {want} اللي طلبتها"
_STORAGE_IN_REQUEST = re.compile(r"(?<![\d.])\d+(?:\.\d+)?\s*(?:gb|tb)\b")
_STORAGE_IN_TITLE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*-?\s*(gb|tb|جيجا|تيرا)", re.I)


def _storage_of(title: str) -> str | None:
    """The storage a title names ("Galaxy A15 64GB 4GB RAM" -> "64GB", "1 تيرا" -> "1TB"): the largest amount, as
    memory (RAM, a few GB) is smaller. None when it names none of at least 32 GB."""
    sizes = []
    for n, unit in _STORAGE_IN_TITLE.findall(_fold(normalize(title or ""))):
        tb = unit.lower() in ("tb", "تيرا")
        sizes.append((float(n) * (1024 if tb else 1), f"{float(n):g}{'TB' if tb else 'GB'}"))
    if not sizes:
        return None
    gb, label = max(sizes)
    return label if gb >= 32 else None


def _storage_alternative(title: str, eng: str) -> str | None:
    """The shopper named a model and its storage ("Galaxy A15 128GB") and this title is that very model in another
    storage: its storage ("64GB"), else None. Everything but the storage must be what they asked (query.why_not)."""
    if not any(u in ("gb", "tb") for _, u in wanted_sizes(eng)) or why_not(title, eng) != "size":
        return None
    rest = " ".join(_STORAGE_IN_REQUEST.sub(" ", eng).split())
    if not rest or not named_model(rest) or why_not(title, rest) is not None or _is_part(title):
        return None
    return _storage_of(title)


def _mark_other_size(p: Product, got: str, eng: str) -> Product:
    want = " / ".join(f"{n}{u.upper()}" for n, u in wanted_sizes(eng) if u in ("gb", "tb"))
    p.alternative = p.other_size = True
    p.best_deal = False
    p.variant = got
    _add_note(p, OTHER_SIZE_NOTE.format(got=got, want=want))
    return p


ALT_CLASS_FLOOR = 0.5  # a named model's alternative under half its typical price is another class of product


ALT_CLASS_CEIL = 3  # ... and over three times it (a new 80,000 iPhone for a used XS Max)


def _below_class(p: Product, plan: dict, typical: float | None) -> bool:
    """An alternative to a NAMED model that costs under half (or many times) what that model typically costs: another class of
    product, not a choice for this shopper (live 2026-12-22: ten 9-15k budget phones offered for "ريد ماجيك 11 برو",
    a gaming flagship). Only with a model named and the judge's typical price; a need or a brand+kind keeps all."""
    product = plan.get("product") or {}
    model = str(product.get("model") or "").strip()
    if not typical or not (re.search(r"\d", model) or lettered_model(english_words(model).split())):
        return False  # (a model is named by its number, "11 Pro", "A15", or its letters, "iPhone XS Max")
    return not typical * ALT_CLASS_FLOOR <= _paid(p) <= typical * ALT_CLASS_CEIL


def _mark_other_model(p: Product) -> Product:
    if not p.other_model:
        p.alternative = p.other_model = True
        p.best_deal = False
        p.note = OTHER_MODEL_NOTE + (f". {p.note}" if p.note and OTHER_MODEL_NOTE not in p.note else "")
    return p


def _ordered(picks: list[Product], options: str = "") -> list[Product]:
    """Show order: cheapest first, whatever the options. An offer whose page doesn't say the size/color the shopper
    named is in stock keeps its "check" badge, and the answer says so, instead of moving down the list.
    Such an offer is never "the best deal" next to one whose page did confirm the size (live 2026-12-11: sneakers in
    43, the judge's best deal was the one card whose page didn't say 43)."""
    if any(p.option and p.option_ok is True for p in picks):
        for p in picks:
            if _size_unsure(p):
                p.best_deal = False
    return _show_order(_one_per_product(picks, options))


def _one_per_product(picks: list[Product], options: str = "") -> list[Product]:
    """One offer per product of a store: the same item reached twice (its colours at one price, an English and an
    Arabic name, two links to one item) showed twice in a row (live 2026-12-02: a Galaxy A56 twice at Amazon, a Beko
    fridge twice at B.TECH). Same store, same price, and the same page, model code or name but for colour words.
    Two links to one item: the same page or the same item number in the link (_item_ids).
    The one kept: the one whose page confirmed the size/colour asked for, then the checked one, then the one named
    like the option the shopper asked for, then the first."""
    want = title_words(options) if options else set()

    def rank(p: Product) -> tuple:
        return (p.option_ok is True, p.verified is True, len(title_words(p.title) & want), not p.alternative)

    out: list[Product] = []
    for p in picks:
        page = _page_id(p.url)
        ids = _item_ids(p.url)
        twin = next((q for q in out if trust.domain(q.url) == trust.domain(p.url) and round(_paid(q)) == round(_paid(p))
                     and (q.url != p.url and (page and _page_id(q.url) == page or ids & _item_ids(q.url))
                          or same_item(q.title, p.title))), None)
        if twin is None:
            out.append(p)
        elif rank(p) > rank(twin):
            out[out.index(twin)] = p
    return out


def _shown_varied(picks: list[Product], plan: dict | None) -> list[Product]:
    """For a need, at most PER_MODEL_SHOWN offers of each model when there are other models to show (the cheapest
    first): the shopper sees their real choice. With one model only, all its offers stay (one result is worse)."""
    if not _wants_variety(plan) or len({_model_key(p.title, plan) for p in picks}) < 2:
        return picks
    several_brands = len({_brand(p.title) for p in picks} - {""}) >= 2
    per: dict[str, int] = {}
    by_brand: dict[str, int] = {}
    out, rest = [], []
    seen = SHOWN.get()
    for p in picks:
        if seen is not None and seen.was_shown(p) or is_preferred(p.url):
            # already on the shopper's screen, or a store the owner wants kept (PREFERRED_STORES): never taken away
            # for variety
            out.append(p)
            continue
        k, b = _model_key(p.title, plan), _brand(p.title)
        per[k] = per.get(k, 0) + 1
        if per[k] > PER_MODEL_SHOWN:
            continue
        by_brand[b] = by_brand.get(b, 0) + 1
        # one brand doesn't fill the list when others were found (live 2026-12-02: six Toshiba fridges)
        (rest if several_brands and b and by_brand[b] > PER_BRAND_SHOWN else out).append(p)
    if len(out) < MIN_RESULTS:  # never fewer offers for the sake of variety
        out += rest[:MIN_RESULTS - len(out)]
    return _ordered(out) if rest else out


def _discount(p: Product) -> int | None:
    """Real discount in %: against the store's own old price, or the checkout coupon."""
    ref = p.old_price if p.old_price and p.old_price > p.price else p.price
    pct = round((ref - _paid(p)) / ref * 100) if ref else 0
    return pct if 3 <= pct <= 90 else None


VERDICT_TTL = 3 * 86400  # a judge verdict on one product page is reused for the same request for 3 days
VERDICT_PRICE_MOVE = 0.15  # ... unless its price moved more than this since (a big move can mean another item)
_VERDICTS: dict[str, dict] = {}  # verdict key -> {page id: verdict}, also kept in the database (see _verdicts)


VERDICTS_VERSION = "__verdicts8__:"  # a new judge prompt: verdicts the older one gave aren't reused


def verdict_key(plan: dict, raw: str, options: str = "") -> str:
    """What a verdict is about: the request as planned and the options the shopper must have. The same request
    (a popular product, a tapped idea, the second round of one search) reuses the verdicts already given."""
    return VERDICTS_VERSION + db.cache_key(f"{plan.get('request') or raw}|{options}", market.current().code)


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


_SIBLING_WORDS = ("plus", "max", "ultra", "mini", "lite", "pro")
_PLUS = re.compile(r"\s*\+(?=\s|$|[^\w])|\s*\+$")


def _names_code(p: Product, codes: list[str]) -> bool:
    """The listing (title or link) carries one of the requested product's model numbers ("FTM-8S" = "ftm8s")."""
    # "Pro+" is "Pro Plus": the "+" is part of the model (live 2026-11-28: "12 Pro+" took "Realme 12 Pro 5G", shown
    # first and then dropped by the judge)
    have = _PLUS.sub(" plus", f"{p.title} {unquote(p.url)}".lower())
    for code in (_squash(_PLUS.sub(" plus", str(x).lower())) for x in codes):
        if len(code) < 4 or not (re.search(r"\d", code) and re.search(r"[a-z]", code)):
            continue  # "a55" or "2024" alone names many products
        # the same letters and digits, with or without - / space between them, and not the start of a longer code
        # ...and not a bigger sibling: "12 Pro" isn't "12 Pro Plus", "16 Pro" isn't "16 Pro Max"
        more = "|".join(w for w in _SIBLING_WORDS if not code.endswith(w))
        if re.search(r"(?<![a-z0-9])" + r"[\s_-]?".join(map(re.escape, code)) + r"(?![a-z0-9])"
                     + (rf"(?![\s_-]*(?:{more})\b)" if more else ""), have):
            return True
    return False


def _vid(p: Product) -> str:
    return _page_id(p.url) or p.url


def _verdicts(key: str) -> dict:
    if key not in _VERDICTS:
        saved = _db_safe(db.cached_search, key, VERDICT_TTL) or {}
        if len(_VERDICTS) > 300:
            _VERDICTS.clear()
        _VERDICTS[key] = {k: v for k, v in saved.items() if isinstance(v, dict)}
    now = time.time()
    return {k: v for k, v in _VERDICTS[key].items() if now - v.get("at", 0) < VERDICT_TTL}


def _save_verdicts(key: str, new: dict) -> None:
    if not new:
        return
    have = _VERDICTS.setdefault(key, {})
    have.update(new)
    _db_safe(db.save_search, key, market.current().code, have)


def _known_verdict(v: dict | None, p: Product) -> dict | None:
    if not v or not v.get("price"):
        return None
    return v if abs(_paid(p) - v["price"]) <= VERDICT_PRICE_MOVE * v["price"] else None


SECOND_LOOK_MIN = 3   # offers from known stores the judge left out, for a second look when it kept too few
SECOND_LOOK_MAX = 25
SECOND_LOOK_NOTE = ("A first look at these candidates kept almost nothing, which leaves the shopper with no real "
                    "choice. Look again, one by one: keep every candidate that is the kind of product and brand asked "
                    "for and doesn't SHOW it misses a requirement (a title that leaves a detail unsaid fits, with "
                    "\"sure\": false). Still drop wrong products, other brands and other variants.\n")

NEW_LOOK_NOTE = ("A first look at these candidates kept only old models or used / refurbished devices, and the shopper "
                 "didn't ask for used. Look again at these, which aren't said to be used: keep every NEW one of the "
                 "kind asked for that can do what the shopper needs, even if it's weaker on paper than the old ones "
                 "(say in the note what to know, e.g. that its memory is only enough for office work and browsing), "
                 "with \"sure\": false when it's borderline. Still drop wrong products, accessories and old or used "
                 "ones.\n")

OVER_LOOK_NOTE = ("Nothing fits the shopper's budget. These candidates cost a little more than it ON PURPOSE: judge them "
                  "on everything else (the kind, size, features asked for) and ignore the budget and any 'cheaper' "
                  "wish; the ones you keep are shown marked as a bit over the budget.\n")


def _old_or_used(p: Product) -> bool:
    return p.condition in SECONDHAND or OLD_MODEL_NOTE in (p.note or "")


def _without_options(raw: str, picked: list[str]) -> str:
    """The request as the judge reads it: the size the shopper picks on the page is on its own line, not in the
    request too (live 2026-12-14: with "مقاس 43" in the request a small judge kept only the copy shop's titles ending
    in "— 43" and none of Jumia's Nike sneakers, whose titles never name a size)."""
    out = raw or ""
    for o in picked:
        nums = re.findall(r"\d+(?:[.,]\d+)?", o.translate(_AR_DIGITS))
        for n in nums:
            out = re.sub(rf"(?:(?:مقاس|سعة|سعه|size)\s*)?(?<![\d.]){re.escape(n)}(?![\d.])(?:\s*([^\W\d_]+))?",
                         lambda m: " " if not m.group(1) or wanted_sizes(english_words(f"5 {m.group(1)}"))
                         else f" {m.group(1)}", out.translate(_AR_DIGITS), flags=re.I)
    out = re.sub(r"\s+", " ", out).strip()
    return f"{out} (option: {'، '.join(picked)})" if out != (raw or "").strip() else out


def _page_checked(plan: dict) -> tuple[list, list[str]]:
    """The requirements for the judge, and the options checked on each offer's own page (a shoe or clothes size, a
    storage...). A requirement that only restates such an option goes: a judge reading "size 43" dropped every Nike
    sneaker on Jumia, whose titles never name a size, and kept one copy shop's card (live 2026-12-14: 1 result)."""
    reqs = list(plan.get("requirements") or [])
    picked = _strs(plan.get("pick_options"), 4, 60)
    nums = set(re.findall(r"\d+(?:[.,]\d+)?", " ".join(picked).translate(_AR_DIGITS)))
    if not nums:
        return reqs, picked

    def restates(r) -> bool:
        if not isinstance(r, str):
            return False
        got = set(re.findall(r"\d+(?:[.,]\d+)?", r.translate(_AR_DIGITS)))
        return bool(got) and got <= nums and len(r.split()) <= 4
    return [r for r in reqs if not restates(r)], picked


async def _judge(products: list[Product], plan: dict, raw: str, minp, maxp, codes: list[str],
                 web_queries: list[str], vkey: str = "", known: list[Product] | None = None,
                 info: dict | None = None, budget: float | None = None, second_look: bool = False
                 ) -> tuple[list[Product], list[Product], str, float | None, list[str]]:
    """Budget, stock and trust filters, then the LLM judge picks the offers that fit.
    `vkey` (verdict_key): candidates judged before for this request keep that verdict and aren't sent again; when
    every candidate has one, no LLM call at all. `known`: offers already checked and shown for this request, given to
    the judge for comparison (prices, summary) but not judged again. `info["failed"]` = True when no model judged.
    Returns (candidates judged, picks, summary, typical price, follow-up suggestions)."""
    if (seen := SEEN_TITLES.get()) is not None:
        seen.extend(p.title for p in products if p.title)
    pool = [p for p in products if (maxp is None or _paid(p) <= maxp) and (minp is None or p.price >= minp)
            and not trust.not_a_store(p.url)
            and not (plan.get("meals_only") and menu_extra(p.title))]  # (a card's "order on WhatsApp" link isn't a product page to check)
    sold_out = [p for p in pool if p.in_stock is False]
    if sold_out:
        log.info("agent: dropped %d sold-out items: %s", len(sold_out), [p.store for p in sold_out][:10])
    pool = [p for p in pool if p.in_stock is not False]
    shady = [p for p in pool if not p.trusted and p.trust_score is not None and p.trust_score < MIN_TRUST]
    if shady:
        log.info("agent: dropped %d items from low-trust shops: %s", len(shady), sorted({p.store for p in shady}))
        pool = [p for p in pool if not any(p is q for q in shady)]
    for p in pool:
        p.discount_pct = _discount(p)
    pool = _candidates(pool, plan)
    fit_first = fit_order(plan)

    picks, summary, typical, follow_ups = [], "", None, []
    saved = await asyncio.to_thread(_verdicts, vkey) if vkey else {}  # the database: off the event loop
    fresh = []
    for p in pool:
        v = _known_verdict(saved.get(_vid(p)), p)
        if v is None or plan.get("_second_look") and not v.get("fit"):  # (a second look is at the refused ones:
            # their saved refusal from the first look would answer it without one)
            fresh.append(p)
        elif v.get("fit"):
            p.note, p.unconfirmed = v.get("note"), not v.get("sure")
            if fit_first and isinstance(v.get("rank"), int):
                p.fit_rank, p.kind = v["rank"], (v.get("kind") or None) if set_kinds(plan) else None
            _judge_flags(p, v)
            picks.append(p)
        else:
            _note_refused([p])
    if isinstance(saved.get("_typical"), dict):
        typical = saved["_typical"].get("price")
    if len(fresh) < len(pool):
        log.info("agent: %d of %d candidates judged before for this request (%d kept)", len(pool) - len(fresh),
                 len(pool), len(picks))
    if fresh and not plan.get("_second_look") and (cut := await asyncio.to_thread(_small_judge_cut, fresh, plan, raw, codes)):
        fresh = [p for p in fresh if not any(p is q for q in cut)]
        _note_refused(cut)
    if fresh:
        items = "\n".join(
            f"{i}. [{p.store}] trust {p.trust_score if p.trust_score is not None else '?'}"
            + (f" ({', '.join(p.trust_signals[:5])})" if p.trust_signals and not p.trusted else "")
            + (f" | CONDITION: {p.condition}" if p.condition else "") + f" | {p.price:g}"
            + (f" ({p.coupon_price:g} with checkout coupon)" if p.coupon_price else "")
            + (f" | -{p.discount_pct}% off" if p.discount_pct else "") + f" | {p.title[:140]}"
            + (f" | link: {_slug(p.url)[:90]}" if _slug_adds(p) else "")
            for i, p in enumerate(fresh))
        before = [q for q in (known or []) + picks]
        second = {"new": NEW_LOOK_NOTE, "over": OVER_LOOK_NOTE}.get(plan.get("_second_look"),
                                                                     SECOND_LOOK_NOTE if plan.get("_second_look") else "")
        known_text = second + (("Offers for this request already checked on their store pages (for comparison and "
                                "your summary; they are NOT candidates, never return them):\n"
                                + "\n".join(f"- [{q.store}] {_paid(q):g} | {q.title[:100]}" for q in before[:12])
                                + "\n") if before else "")
        log.info("agent: judging %d candidates", len(fresh))
        _progress(f"بقارن {count_ar(len(fresh), 'عرض')} من {count_ar(len({p.store for p in fresh}), 'متجر')} وبشيل اللي مش مطابق...")
        tj = time.monotonic()
        try:
            reqs, picked = _page_checked(plan)
            prompt = JUDGE_PROMPT.format(
                raw=_without_options(raw, picked), req=json.dumps(reqs, ensure_ascii=False),
                options=(f"Options the shopper picks on the product page ({json.dumps(picked, ensure_ascii=False)}): "
                         "each offer's own page is checked for them after you, so a title that doesn't show them "
                         "still fits (most store titles never name a size); drop only a title that names ANOTHER "
                         "value.\n") if picked else "",
                prefs=json.dumps(plan.get("preferences") or [], ensure_ascii=False),
                avoid=json.dumps(plan.get("avoid", []), ensure_ascii=False), minp=minp, maxp=maxp, items=items,
                codes=json.dumps(codes, ensure_ascii=False), known=known_text, can_do=CAN_DO,
                kinds=(f"The shopper wants a SET of different kinds, or didn't say which of these kinds they want: "
                       f"{json.dumps(set_kinds(plan))}. Judge each "
                       "candidate on its own: ONE good item of any of these kinds fits (a single tie, a single belt); "
                       "the shopper buys the pieces separately, so never require one product that has every kind, "
                       "and requirements about the set as a whole (matching, one style) only rule out items that "
                       "clash with it. Return the fitting ones of EVERY kind (the best few of each), not just one "
                       "kind, and typical_price null. Each match's \"kind\" is one of these kinds, written as above; "
                       "an item of none of them (skincare for makeup, a body lotion for perfume) doesn't fit.\n")
                if set_kinds(plan) else "",
                suggested=json.dumps(plan.get("suggested_products") or [], ensure_ascii=False))
            verdict = await llm.ask_json(prompt, timeout=min(20, budget or 20),
                                         budget=budget or plan.get("judge_budget") or JUDGE_BUDGET, prefer="strong",
                                         step="judge")  # the big call: give it time, it decides quality
            TIMES["judge"] = round(time.monotonic() - tj, 1)
            _save_debug("last_judge.json", {"request": raw, "plan": {k: v for k, v in plan.items() if k != "check_hits"},
                                            "prompt": prompt, "verdict": verdict})
            log.info("agent: judge kept %d of %d (model %s)", len(verdict.get("matches") or []), len(fresh),
                     llm.last_model())
            summary = verdict.get("summary", "")
            follow_ups = _strs(verdict.get("suggestions"), 4, 60)
            if isinstance(verdict.get("typical_price"), (int, float)) and verdict["typical_price"] > 0:
                typical = float(verdict["typical_price"])
            best = _index(verdict.get("best_deal_id"))
            if best is not None and 0 <= best < len(fresh):
                fresh[best].best_deal = True
            # alternatives only when nothing at all fits (not when earlier offers already do)
            alternatives = not verdict.get("matches") and not picks and not known
            # an alternative is still the kind of product asked for (live 2026-12-02: a keychain and rust paint
            # offered for a car cover): one the judge doesn't say is, isn't shown
            chosen = verdict.get("matches") or ([a for a in verdict.get("alternatives") or []
                                                 if isinstance(a, dict) and a.get("same_kind") is True]
                                                if alternatives else None) or []
            now, fits, ranked_before = time.time(), {}, len(picks)
            lines = _brand_lines(plan, [q.title for q in fresh] + [q.title for q in known or []])
            for place, m in enumerate(chosen):
                i = _index(m.get("id") if isinstance(m, dict) else m)
                if i is not None and 0 <= i < len(fresh):
                    p = fresh[i]
                    if alternatives and _below_class(p, plan, typical):
                        log.info("agent: %s at %s is far below a %s model: no alternative", p.title[:60], p.store,
                                 typical)
                        continue
                    if not alternatives and _misses_named_brand(p, plan, lines):
                        log.info("agent: %s at %s names none of the brands asked for: not a match", p.title[:60], p.store)
                        continue
                    if fit_first and not alternatives:  # the judge's order: best fit for this shopper first
                        p.fit_rank = ranked_before + place
                        # a set's kinds take turns on the list; a need's kinds stay together, in the judge's order
                        # (live 2026-12-07: fans between the air coolers for "حاجة تبرد الأوضة")
                        p.kind = str(m.get("kind") or "").strip().lower()[:40] or None if set_kinds(plan) else None
                        if p.kind and _off_set(p.kind, plan):  # (live 2026-12-19: 5 Korean "skincare gift set"s
                            # among 8 for "بتحب الميكب والبرفانات")
                            log.info("agent: %s is a %r, none of the set's kinds: not a match", p.title[:60], p.kind)
                            continue
                    p.note = _without_unsaid_amounts(_without_guessed_feet(m.get("note"), p.title), p.title,
                                                    SHOPPER_SAID.get())
                    p.unconfirmed = m.get("sure") is False
                    if _CHECK_WORDS.search(p.note or ""):  # (an offer its own note says to check is no best deal)
                        p.best_deal = False
                    if p.unconfirmed and _names_code(p, codes):
                        # the requested model's own number is on the listing: the exact product, whatever the
                        # judge's note says (live 2026-11-24: Fresh FTM-8S flagged "model doesn't match")
                        p.unconfirmed, p.note = False, None
                    p.alternative = alternatives
                    _judge_flags(p, {"copy": m.get("copy") is True, "other": m.get("other_kind") is True,
                                     "small": m.get("small") is True, "old": m.get("old") is True})
                    picks.append(p)
                    if not alternatives:
                        fits[id(p)] = p
            _note_refused(p for p in fresh if id(p) not in fits)  # (an alternative isn't what was asked either)
            try:  # a lesson for the small judge, which judges beside the LLM (it changes nothing yet)
                shadow = await asyncio.to_thread(_judge_lesson, fresh, fits, plan, raw, codes, llm.last_model() or "")
                if shadow and (rows := _JUDGE_SHADOW.get()) is not None and len(rows) < 6:
                    rows.append(shadow)
            except Exception as e:
                log.info("agent: judge lesson: %s: %s", type(e).__name__, e)
            if vkey:  # remembered for the next round / the next shopper asking the same
                new = {_vid(p): {"fit": id(p) in fits, "sure": not p.unconfirmed if id(p) in fits else False,
                                 "note": (p.note or "")[:200] if id(p) in fits else "", "price": _paid(p), "at": now,
                                 **({"rank": p.fit_rank, "kind": p.kind} if id(p) in fits and p.fit_rank is not None
                                    else {}),
                                 **({"copy": True} if p.suspect else {}),
                                 **({"other": True} if p.variant == OTHER_KIND_LABEL else {}),
                                 **({"small": True} if p.variant == SMALL_SIZE_LABEL else {}),
                                 **({"old": True} if p.note and OLD_MODEL_NOTE in p.note else {})}
                       for p in fresh}
                if typical:
                    new["_typical"] = {"price": typical, "at": now}
                await asyncio.to_thread(_save_verdicts, vkey, new)
        except llm.LLMError as e:
            # the simple word rules miss many titles (Arabic vs English, "2000 وات" vs "2000W"); the candidates
            # all came from searches for this request, so show the cheapest of them rather than nothing
            if info is not None:
                info["failed"] = True
            # the request's own words in English (no model): the offers with most of them or the model's number,
            # and always the brand and size the shopper wrote
            eng = _fallback_words(raw, plan)
            guess =[p for p in _fitting(fresh, eng) if _matches_request(p, eng)] if eng else []
            counts = {"raw": raw[:80], "eng": eng, "fresh": len(fresh), "fitting": len(guess)}
            # (a set's kinds and the products the planner picked for a need name what fits, often in the titles'
            # own English: live 2026-12-02 suit accessories searched in Arabic, judged by no model, showed nothing)
            named = set_kinds(plan) + [re.sub(r"\([^)]*\)", "", x) for x in plan.get("suggested_products") or []]
            # the kind the planner understood and its own English searches name the product in the titles' words
            # (live 2026-12-20: "حامل لاب توب معدن قوي" in Arabic vs English titles, and the suggested products'
            # brand words, rare in the pool, outweighed "laptop stand": 0 of 50 kept, though most were stands)
            want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
            named += [str(want.get("kind") or "")] + _strs(plan.get("queries"), 6, 120)
            asked = [without_age(q) for q in (raw, plan.get("request") or "")]
            guess = (guess or [p for p in _fallback_pick(fresh, asked + [without_age(q) for q in web_queries + named])
                               if _matches_request(p, eng)])
            if len(guess) < JUDGE_DOWN_RESULTS:  # (style words like "مودرن" outweighed the product's own name)
                guess += [p for p in _head_noun_pick(fresh, asked)
                          if p not in guess and _matches_request(p, eng)]
            if len(guess) < JUDGE_DOWN_RESULTS:
                guess += [p for p in _clothes_pick(fresh, " ".join(asked)) if p not in guess and _matches_request(p, eng)]
            guess = _heard_first(guess, raw)[0][:JUDGE_DOWN_RESULTS]
            if info is not None:  # (the live check prints how the guess went)
                info["fallback"] = {**counts, "kept": len(guess)}
            for p in guess:
                p.unconfirmed = True
            picks += guess
            log.warning("agent: judge failed: %s", e.details or e)
            summary = ("الموديلات المجانية مشغولة دلوقتي فمقدرتش أراجع النتايج بدقة، فدي مرتبة بالسعر بس "
                       "واتأكد من الموديل في كل واحدة. جرب تاني كمان دقيقة لنتيجة أدق.")
    if (second_look and fresh and not plan.get("_second_look") and info is not None and not info.get("failed")
            and len([p for p in picks if not p.alternative]) + len(known or []) < MIN_RESULTS):
        # a judge that kept too few of many offers from known stores: one more look at the ones it left out (live
        # 2026-12-14: a small model kept 2 copy-shop cards of 50 and none of 15 Nike sneakers on Jumia). Thin answers
        # are the worst a shopper can get; this costs one model call, only then
        rest = [p for p in fresh if not any(p is q for q in picks) and (p.trusted or (p.trust_score or 0) >= 60)]
        if len(rest) >= SECOND_LOOK_MIN:
            try:
                _, more, _, _, _ = await _judge(rest[:SECOND_LOOK_MAX], {**plan, "_second_look": True}, raw, minp,
                                                maxp, codes, web_queries, vkey, known=(known or []) + picks, info={},
                                                budget=budget)
                more = [p for p in more if not p.alternative]
                log.info("agent: a second look at %d offers the judge left out kept %d", len(rest), len(more))
                picks += more
            except Exception as e:  # (never costs the answer)
                log.info("agent: second look failed: %s", e)
    if (second_look and pool and not plan.get("_second_look") and info is not None and not info.get("failed")
            and picks and all(_old_or_used(p) for p in picks)
            and not _WANTS_USED.search(_fold(" ".join([raw, str(plan.get("request") or "")])))):
        # every offer kept is an old model or used while new ones of the kind were among the candidates (live
        # 2026-12-19: 10 old Latitudes and EliteBooks for "تجارة، وورد وإكسل وتصفح" under 20 thousand, new Asus
        # laptops at B.TECH left out): one more look at the new ones, the shopper's choice comes first
        # (from every candidate: one refused by an earlier search of this request has a saved verdict and isn't
        # "fresh", live 2026-12-19: the new Asus laptops never reached this look)
        rest = [p for p in pool if not any(p is q for q in picks) and not _WANTS_USED.search(_fold(p.title))
                and (p.trusted or (p.trust_score or 0) >= 60)]
        if rest:
            try:
                _, more, _, _, _ = await _judge(rest[:SECOND_LOOK_MAX], {**plan, "_second_look": "new"}, raw, minp,
                                                maxp, codes, web_queries, vkey, known=(known or []) + picks, info={},
                                                budget=budget)
                more = [p for p in more if not _old_or_used(p)]
                log.info("agent: a look at %d new offers beside only old or used ones kept %d", len(rest), len(more))
                picks = more + picks
            except Exception as e:  # (never costs the answer)
                log.info("agent: new offers' look failed: %s", e)
    if not picks and not known and pool:
        # the judge (now or a verdict kept from an earlier search of the same request) kept nothing, while offers
        # say the very product asked for: its brand, its name and its size (live 2026-12-02: "برفان ديور سوفاج 100
        # ملي" showed Sauvage 100 ml offers, then answered 0). One refusal of everything is the doubtful verdict:
        # those offers stay, marked to check, never as the best deal
        picks = _named_product_offers(pool, plan, raw)
    return pool, picks, summary, typical, follow_ups


def _without_wear_size(eng: str) -> tuple[str, bool]:
    """Clothes and shoes: "36", "XL", "43" is the size, which no store search title says, not a model number (live
    2026-12-09: jeans in 36 shown as "other models of the same brand"; 2026-12-10: "جزمة رياضي رجالي مقاس 41" with
    no judge kept 1 of 42 shoes). Returns (the words without it, whether one was taken out): the size is checked on
    each offer's page (pick_options) or its card says to check it."""
    if not (kinds_in(eng) & WEAR_KINDS):
        return eng, False
    words = eng.split()
    kept = [w for w in words if not _ONLY_FOR_WHO.fullmatch(w) or w in WHO_WORDS]
    return " ".join(kept), len(kept) < len(words)


def _fallback_words(raw: str, plan: dict) -> str:
    """The words offers must have when no model could judge them: the shopper's own words in English without their
    budget (live 2026-12-10: "لابتوب للمذاكرة تحت 20 ألف" kept "20" as a model number, so every laptop was "another
    model" and 1 of 32 offers was shown), and when those name no kind of product, the kind the planner understood
    ("حاجة أنضف بيها السجاد" -> "carpet cleaner"): the model already understood the request, only judging failed."""
    eng = english_words(without_age(_without_budget(raw)))
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = english_words(str(want.get("kind") or "")) if not kinds_in(eng) else ""
    if kind and kinds_in(kind):  # a kind our rules know (else its words would only be one more thing to match)
        eng = f"{eng} {' '.join(sorted(kinds_in(kind)))}".strip()
    return _without_wear_size(eng)[0]


def _index(v) -> int | None:
    """A candidate's id as the judge wrote it: 3, 3.0, "3" or "#3" (smaller models write ids as text: live
    2026-12-08 an air conditioner search judged by a Cloudflare model kept nothing of 60 checked offers)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and (m := re.fullmatch(r"\s*#?\s*(\d{1,4})\s*", v)):
        return int(m.group(1))
    return None


# the answer when no model could judge the offers found and none is shown (main._older_answer adds OLDER_NOTE)
UNCONFIRMED_ONLY = ("لقينا {n} ممكن يناسبوا طلبك، بس مقدرناش نتأكد من سعرهم{what} من صفحة المتجر دلوقتي، "
                    "فمش بنعرضهم عشان ميطلعش سعر غلط. جرب تاني كمان شوية.")
OLD_ADS_ONLY = ("كل اللي لقيناه لطلبك إعلانات من أشخاص نازلة من أكتر من 3 شهور، وغالبًا الحاجة اتباعت، فمش بنعرضها. "
                "جرب تاني بعد كام يوم، أو اكتب موديل قريب منه.")


def _unconfirmed_line(unchecked: list[dict], options: str = "") -> str:
    """Why nothing is shown though offers were found: old ads (their price is on the page, the item most likely
    gone), else offers whose price no page confirmed."""
    left = [u for u in unchecked if not (isinstance(u, dict) and u.get("old_ad"))]
    if unchecked and not left:
        return OLD_ADS_ONLY
    return UNCONFIRMED_ONLY.format(n=count_ar(len(left), "عرض"), what=" ومقاسهم" if options else "")


NOTHING_FIT = ("مالقيناش عرض متأكدين إنه مطابق لطلبك{what} وسعره ظاهر على صفحة المتجر دلوقتي. جرب تكتب الطلب "
               "بشكل أوسع شوية (ماركة أو مواصفة أقل) أو جرب تاني كمان شوية.")
REVIEW_FAILED = ("الموديلات الذكية مشغولة دلوقتي فمقدرناش نراجع العروض اللي لقيناها ونتأكد إنها مناسبة لطلبك، "
                 "ده مش معناه إن مفيش. جرب تاني كمان دقيقة.")
OLDER_NOTE = "ودي نتيجة نفس الطلب من بحث سابق، والأسعار اتأكدنا منها تاني دلوقتي من صفحة كل متجر."
NAMED_ONLY_NOTE = "اسمه ومقاسه مطابقين لطلبك بس ماقدرناش نأكد كل التفاصيل، اتأكد منه في صفحة المتجر"


def _named_product_offers(pool: list[Product], plan: dict, raw: str) -> list[Product]:
    """Offers whose title names the exact product asked for, by the word rules alone: the request names a brand and
    a product name (the planner's model in English, or an Arabic name heard in the titles), the title says both, and
    nothing in it contradicts the request (query.why_not: kind, size, edition, concentration...). A vague request
    ("a good fridge") gets none: the judge's choice stands there."""
    eng = english_words(_without_budget(raw))
    if not eng or not any(w in BRANDS for w in eng.split()):
        return []
    product = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    model = [w for w in re.findall(r"[a-z0-9]+", _fold(str(product.get("model") or ""))) if len(w) > 1
             and w not in eng.split()]
    named, heard = _heard_first(pool, raw)
    if not (model or heard):
        return []
    terms = " ".join([eng, *heard])
    out = []
    for p in sorted(named, key=_paid):
        t = _fold(p.title)
        if all(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) for w in model) \
                and why_not(p.title, terms) is None and not _is_part(p.title):
            p.unconfirmed, p.best_deal, p.alternative = True, False, False
            _add_note(p, NAMED_ONLY_NOTE)
            out.append(p)
    if out:
        log.info("agent: judge kept none; %d offers name the product asked for: kept, marked to check", len(out))
    return out[:JUDGE_DOWN_RESULTS]


def _search_terms(plan: dict, raw: str, budget_text: str | None) -> tuple:
    """What run() searches and judges with, from a plan the shopper changed while it ran:
    (model codes, the request with its requirements, min price, max price, page options, verdict key)."""
    codes = [c for c in plan.get("model_codes", []) if isinstance(c, str) and c.strip()]
    want = plan.get("request") or raw
    if reqs := [r for r in plan.get("requirements") or [] if isinstance(r, str)]:
        want += " (" + "; ".join(reqs[:6]) + ")"
    maxp, minp = plan.get("max_price"), plan.get("min_price")
    if not plan.get("budget_ok"):
        minp, maxp = settle_budget(plan, budget_text or raw)
    options = "، ".join(_strs(plan.get("pick_options"), 4, 60))
    return codes, want, minp, maxp, options, verdict_key(plan, raw, options)


async def run(raw: str, plan: dict | None = None, budget_text: str | None = None) -> dict:
    """Search for one request. `plan` comes from plan_turn() when the chat already planned it;
    `budget_text` is what the shopper actually wrote (all their messages), used to check a budget is real."""
    TIMES.clear()
    instant = INSTANT.get()
    SCREEN.set(instant["screen"] if instant else {"n": 0})
    more: dict | None = None  # what another search round in more stores needs, when the shopper may ask for one
    if plan is None:
        llm.reset_usage()  # (a chat turn resets it before planning, in main._chat_turn)
        websearch.reset_usage()
    t0 = time.monotonic()
    if plan is None:
        if not llm.available():
            return await run_rules(raw, note="شغالين من غير LLM (مفيش مفتاح في .env)، فالفهم بسيط.")
        try:
            log.info("agent: understanding %r", raw)
            plan = await plan_turn([{"role": "user", "text": raw}])
        except llm.LLMError as e:
            log.warning("agent: planner failed: %s", e.details or e)
            return await run_rules(raw, note=BUSY_NOTE)
    seed: list[dict] = list(plan.get("check_hits") or [])  # the planner already saw them (plan_turn hits)
    if (steer := STEER.get()) is not None:
        steer.request, steer.product = plan.get("request") or raw, plan.get("product")
    plan = _take_steer(plan, searched=False) or plan  # added before anything was searched: searched as one request
    kinds = set_kinds(plan)
    # a set of kinds is searched kind by kind as the planner wrote it: checking "the product" against the web would
    # narrow it to one of them
    if websearch.available() and llm.available() and not plan.get("simple") and not plan.get("checked") and not kinds:
        plan, seed = await _check_plan(plan, plan.get("request") or raw)
    queries = [q for q in plan.get("queries", []) if isinstance(q, str) and q.strip()][:2] or [raw]
    web_queries = [q for q in plan.get("web_queries", []) if isinstance(q, str) and q.strip()
                   ][:max(MAX_WEB_QUERIES, len(kinds))] or queries
    # (a thing's three dimensions are searched as its longest side, as the stores name it; the judge gets all three)
    said = plan.get("request") or raw
    queries, web_queries = [box_to_side(q, said) for q in queries], [box_to_side(q, said) for q in web_queries]
    codes = [c for c in plan.get("model_codes", []) if isinstance(c, str) and c.strip()]

    TIMES["understand"] = round(time.monotonic() - t0, 1)
    shown_ledger = Shown(_wanted_words(plan, raw), **_kind_gate(plan, raw), best_from=_best_class(plan, raw))
    SHOWN.set(shown_ledger)  # (before any side task starts: they share this ledger)
    if instant:  # the shelf's offers already on screen are this search's too: never gone without a reason
        instant["ledger"] = shown_ledger
        shown_ledger.note_named(instant["results"])
    FEATURES_WANTED.set(_features_wanted(" ".join([plan.get("request") or raw, raw])))
    SEEN_TITLES.set([])
    SHOPPER_SAID.set(budget_text or "")
    want = plan.get("request") or raw
    maxp, minp = plan.get("max_price"), plan.get("min_price")
    if not plan.get("budget_ok"):  # (a chat turn settled it already, in main: settle_budget)
        minp, maxp = settle_budget(plan, budget_text or raw)
    _drop_unasked_brand(plan, budget_text or raw)
    options = "، ".join(_strs(plan.get("pick_options"), 4, 60))
    vkey = verdict_key(plan, raw, options)
    # a budget and no exact model: our checked price pages in the budget, shown right away and kept for the answer
    shelf_all = await asyncio.to_thread(budget_shelf, plan, raw, minp, maxp)
    firsts: list[Product] = []
    if shelf_all and (shown_shelf := shelf_firsts(shelf_all, plan)):
        firsts = _shown_varied(_ordered(_label_other_models(_keep_budget(shown_shelf[:SHELF_MAX], minp, maxp)[0], raw)),
                               plan)
        SHELF_SHOWN.set(None)
        _partial({"results": [p.to_dict() for p in firsts], "count": len(firsts), "request": plan.get("request") or raw,
                  "understood": plan.get("understood", ""), "summary": _honest_summary("", firsts, pending=True),
                  "note": "دي أول اختيارات في ميزانيتك من صفحات الأسعار بتاعتنا (أسعارها اتشيّكت النهارده)، ولسه بدور في باقي المتاجر..."})
        SHELF_SHOWN.set([p.to_dict() for p in firsts])
    else:
        SHELF_SHOWN.set(None)
    shelf_ranked = asyncio.create_task(rank_shelf(shelf_all, plan.get("request") or raw, need=_need_fit(plan),
                                                  planned=shelf_firsts(shelf_all, plan))) if shelf_all else None
    # what our own price list (the big stores' category pages, read every day) already has for this request. Its
    # titles are English: a request with no English word gets them from a light model first
    shelf = web_queries + queries
    has_words = lambda texts: any(re.search(r"[a-z]", w) for w in _latin_words(texts))  # numbers alone
    # ("غسالة 7 كيلو") don't find a product among English titles: the planner's English product fields first (no
    # LLM call), a light model only when the planner wrote no English at all
    if not has_words(codes + shelf):
        shelf = shelf + _product_words(plan)
    if not has_words(codes + shelf) and llm.available():
        shelf = shelf + await _catalog_queries(want)
    stocked = await asyncio.to_thread(_catalog_offers, shelf, codes, plan)
    # Egyptian local brands' own products (app/brands.py, a database read): a clothes request finds them with the
    # big stores' (each is checked on its own shop before it's shown, like every offer)
    local = await asyncio.to_thread(_db_safe, local_brands.search_offers, shelf + codes, plan.get("request") or raw,
                                    maxp) or []  # (in the shopper's budget, like the rest of the answer)
    seen_local = {p.url for p in stocked}
    stocked += [p for p in local if p.url not in seen_local]
    # the small stores' full lists, read ahead of time (app/shelf.py): often the lowest price
    seen_local = {p.url for p in stocked}
    stocked += [p for p in await asyncio.to_thread(_shelf_finds, plan, raw, codes + web_queries + queries, minp, maxp)
                if p.url not in seen_local]
    # the index's products with the attributes the shopper asked for: checked and shown in seconds, no LLM call
    indexed = await asyncio.to_thread(_index_offers, plan, minp, maxp)
    have = {p.url for p in stocked}
    stocked = _reachable_first(stocked + [p for p in indexed if p.url not in have])
    indexed = _reachable_first(indexed)
    covered = {trust.domain(p.url) for p in stocked}
    judged: dict = {}
    quick = indexed or _shelf_firsts(stocked, raw, plan, minp, maxp)
    fast = asyncio.create_task(_index_first(quick, options, raw, plan, judged, minp, maxp)) if quick and VERIFY_PICKS else None
    # the big stores' own search pages, side by side with the web search: no LLM call, every product they sell
    # (not only the ones on our price list's category pages)
    budget = {"minp": minp, "maxp": maxp} if maxp and _open_budget(plan) else {}
    # the stores the owner wants in this kind of request, and a few smaller stores that sold this kind before: their
    # own search pages, one each (app/storesearch.py), read side by side with the big stores' own search
    extra = preferred_searches(plan, raw) + used_searches(plan, raw)
    extra += await asyncio.to_thread(storesearch.pick, plan, raw, preferred_domains() | direct_domains(["x"]),
                                     _preferred_queries(plan, raw))
    if extra:
        budget = {**budget, "extra": extra}
    if broad := brand_kind_query(plan):
        budget = {**budget, "broad": broad}
    direct = asyncio.create_task(_store_search(queries + web_queries, **budget)) if websearch.available() else None
    found_direct: dict = {"products": [], "errors": {}}
    # noon's links for this request (a database read): looked up while the stores are searched, not after
    noon_task = asyncio.create_task(asyncio.to_thread(_db_safe, noon_index.links, plan.get("product"), codes, None,
                                                      plan.get("request") or raw))
    noon_for = (json.dumps(plan.get("product"), sort_keys=True, default=str), tuple(codes), plan.get("request") or raw)
    handoff: asyncio.Future = asyncio.get_running_loop().create_future()  # the first round's judged offers

    if direct:
        def took(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception() is None:
                found_direct["products"], found_direct["errors"] = t.result()
        direct.add_done_callback(took)

    async def first_round():
        """Our price list's offers and the big stores' own search results: judged and checked on their pages, and
        shown first while the other stores are searched on the web. With offers from our price list in hand, the
        big stores' search gets FIRST_STORE_WAIT seconds: a slow one (live 2026-12-02: 12-16 s) mustn't hold back
        the first results; what it finds later goes to the judge with the web's offers (no extra LLM call)."""
        pool = list(stocked)
        try:
            if direct:
                await asyncio.wait([direct], timeout=FIRST_STORE_WAIT if stocked else None)
                if direct.done() and not direct.cancelled() and direct.exception() is None:
                    got = direct.result()[0]
                    pool += [p for p in got if p.url not in have]
            if not pool:
                return None
            return await _first_results(pool, plan, raw, minp, maxp, codes, web_queries, options, vkey,
                                        judged, handoff=handoff)
        finally:
            _hand(handoff, None)
    first = asyncio.create_task(first_round()) if stocked or direct else None
    if first is None:
        _hand(handoff, None)
    # the well-known stores group of the web search goes to the big stores we don't read ourselves: a store our price
    # list already has this request's offers of, or whose own search page we read (above), took most of its places
    # (live 2026-12-11: Jumia 9-18 of the hits, 15 of them cut, while Raya, Select, Carrefour got 0-2)
    famous = _without_own(_famous_sites(plan), stocked, direct_domains(queries + web_queries) if direct else set())
    searched = web_queries
    try:
        if websearch.available():
            source = "web"
            if reqs := [r for r in plan.get("requirements") or [] if isinstance(r, str)]:
                want += " (" + "; ".join(reqs[:6]) + ")"
            # (an iPhone no longer made is in no big store: what they have here is the brand's new ones)
            old = lettered_model(english_words(str(plan.get("request") or "")).split()) and not _is_part(raw)
            if len(stocked) >= CATALOG_ENOUGH and len(covered) >= 2 and not old:
                # the big stores' offers are already here: one web search round (not 2-3) for the other shops, and
                # the well-known group's places go to the big stores we don't read ourselves
                searched = web_queries[:1]
                famous = [d for d in famous if not any(trust._match(c, d) for c in covered)] or famous
                log.info("agent: %d offers from our price list (%s): searching the web with %d query instead of %d",
                         len(stocked), sorted(covered), len(searched), len(web_queries))
            products, errors = await _web_find(searched, seed, famous, want=want,
                                               named=_domains(plan.get("shopper_stores")))
        else:
            source = "stores"
            products, errors = await _search_all(queries)
        # only the first round's judge is waited for (its offers aren't judged twice); its page checks go on side
        # by side with the judge of the rest, so the shopper doesn't wait for one and then the other
        pre = await handoff
        if direct:  # (what the first round had no time for goes to the judge with the web's offers)
            await asyncio.wait([direct])
            if not direct.cancelled() and direct.exception() is None:
                found_direct["products"], found_direct["errors"] = direct.result()
        products = found_direct["products"] + products
        errors = {**errors, **found_direct["errors"]}
    except BaseException:
        for task in (first, fast, direct, noon_task, shelf_ranked):
            _drop(task)
        raise
    if steered := _take_steer(plan, searched=True):  # the shopper added to the request while we searched
        plan, raw = steered, steered.get("request") or raw  # (the judge reads the request as it is now)
        codes, want, minp, maxp, options, vkey = _search_terms(plan, raw, budget_text)
        shown_ledger.changed(_wanted_words(plan, raw), **_kind_gate(plan, raw), best_from=_best_class(plan, raw))
        pre = None  # the first round's offers were picked for the old request: judged again with the rest
        _drop(first)
        first = None
    if pre:  # the price list's offers were judged already: only the rest goes to the judge now
        early_ids = {_vid(p) for p in pre["pool"]}
        products = [p for p in _dedupe(products) if _vid(p) not in early_ids]
    else:
        products = _dedupe(stocked + products)
    # the price pages' offers shown first were never judged: they go to the judge with the rest, so one it turns down
    # leaves the screen and an old or copy one gets its mark (live 2026-12-19: an old Dell Latitude shown unmarked,
    # named as the cheapest)
    have_ids = {_vid(p) for p in products} | ({_vid(p) for p in pre["pool"]} if pre else set())
    products = products + [p for p in firsts if _vid(p) not in have_ids]
    minp = _around_floor(plan, products, minp, maxp)
    review: dict = {}  # review["failed"]: no model could judge these offers now
    try:
        pool, picks, summary, typical, follow_ups = await _judge(products, plan, raw, minp, maxp, codes, web_queries,
                                                                 vkey, known=pre["picks"] if pre else None, info=review,
                                                                 second_look=True)
        if not picks and firsts:  # a judge that kept nothing at all proves nothing about our price pages' offers
            shown_ledger.refused -= {_vid(p) for p in firsts}
        shown_ledger.mark(picks)
        early = await first if first and pre else None
        judged = _dedupe(list(pre["pool"]) + products) if pre else products
        kept = picks + ((early["shown"] + early["later"]) if early else [])
        _funnel("offers", [p.url for p in judged])
        if (seen := SEEN_TITLES.get()) is not None:  # (the price list's offers judged on the early path too)
            seen.extend(p.title for p in judged if p.title)
        _funnel("fit", [p.url for p in kept])
        kept_urls = {p.url for p in kept}
        judged_out = [{"store": p.store, "title": p.title, "price": p.price} for p in judged
                      if p.url not in kept_urls][:JUDGED_OUT_SHOWN]
    except BaseException:
        for task in (first, fast, noon_task, shelf_ranked):
            _drop(task)
        raise
    if pre and pre.get("alternatives") and not pre["picks"] and all(p.alternative for p in picks):
        # no store has what was asked, on our price list or the web: the price list's closest offers the first judge
        # named (the web's own alternatives, if any, with them)
        have = {_vid(p) for p in picks}
        picks = picks + [p for p in pre["alternatives"] if _vid(p) not in have]
    if first and not pre:
        _drop(first)  # (its judge failed: nothing more will come from it)
    shown_first = early["shown"] if early else []
    typical = typical or (early["typical"] if early else None)
    picks = list({id(p): p for p in picks}.values())
    gone, unchecked, pool_size = 0, [], len(pool) + (len(early["pool"]) if early else 0)
    if early:
        gone = early["gone"]
        picks = early["later"] + picks
        unchecked += early.get("unchecked") or []
    # the model they named has fewer than MIN_RESULTS offers even before the page checks (which only take offers
    # away): its nearest models are looked up and checked side by side with those checks, not after them (live
    # 2026-12-06: ~25 s more after the checks for A56, iPhone 16 Pro, A15 128GB). Used below only if still needed.
    seen_first = {_vid(p) for p in shown_first}
    if len([p for p in shown_first + [q for q in picks if _vid(q) not in seen_first]
            if not p.alternative]) < MIN_RESULTS:
        alts = asyncio.create_task(_other_models_instead(raw, plan.get("request") or raw, minp, maxp, options,
                                                         found=_dedupe(products), have=shown_first + picks,
                                                         most=OTHER_MODELS_MAX))
        if (me := asyncio.current_task()) is not None:  # the shopper left: its page checks stop too
            me.add_done_callback(lambda _: _drop(alts))
    else:
        alts = None
    # each phone (or product named by its own code) at its lowest price among the stores we read, for a request that is
    # a choice, not one exact model (its own searches cover every store already)
    lookup = VERIFY_PICKS and _open_budget(plan) and not kinds
    devices = _is_device_request(plan, raw)
    strict = _asks_memory(options, plan)
    twins, tried, based = [], [], []

    def shelf_fits() -> list[Product]:
        return [p for p in shelf_all or [] if _vid(p) not in shown_ledger.refused and not shown_ledger.unfit(p.title)
                and (maxp is None or _paid(p) <= maxp) and (minp is None or _paid(p) >= minp)]
    # (with nothing found at all, too: the round in other stores below is the shopper's only chance of an offer)
    if (picks or shown_first or source == "web") and VERIFY_PICKS:
        if picks:
            _progress(f"بفتح صفحة كل نتيجة ({len(picks)}) وبتأكد إنها متوفرة وإن سعرها لسه زي ما هو...")
        tv = time.monotonic()
        before = list(shown_first)
        spare: list[Product] = []
        if lookup and (picks or shown_first):
            # the models' cheaper offers at other stores are opened with the results, not after them, and one phone's
            # long tail of dearer offers waits (the free server's small CPU: live 2026-12-23, 87 s)
            try:
                based = shown_first + picks
                if plan.get("wants_best"):
                    based = based + shown_ledger.keep(based, minp, maxp)
                    based += _more_models(based, shelf_fits(), plan)
                twins = await asyncio.to_thread(_twins, based, list(pool) + list(products), devices)
                if devices and not options and _wants_variety(plan):
                    picks, spare = _spares(shown_first, picks, _per_device(plan))
                tried = [_replace(p) for p in _cheaper_twins(based, twins, minp, devices, strict)
                         ][:max(0, min(TWINS_WITH, VERIFY_MAX - len(picks)))]
            except Exception as e:  # never costs the answer
                log.warning("agent: other offers of the models found: %s: %s", type(e).__name__, e)
        extra_ids = {id(p) for p in tried}
        # each web offer joins the ones on screen as soon as its own page confirms it (not after the slowest page)
        picks, more_unchecked, more_gone = await checked_only(
            picks + tried, options, on_checked=lambda done: _preview(
                before + [p for p in done if id(p) not in extra_ids], plan, raw, options, MORE_NOTE))
        picks = [p for p in picks if id(p) not in extra_ids]
        extra_urls = {p.url for p in tried}
        more_unchecked = [u for u in more_unchecked if u["url"] not in extra_urls]
        if spare := _spares_needed(spare, shown_first + picks):
            more_picks, un, out = await checked_only(spare[:VERIFY_MAX], options, quick=True)
            picks, more_unchecked, more_gone = picks + more_picks, more_unchecked + un, more_gone + out
        TIMES["verify"] = round(time.monotonic() - tv, 1)
        seen_ids = {_vid(p) for p in shown_first}
        picks = shown_first + [p for p in picks if _vid(p) not in seen_ids]
        unchecked += more_unchecked
        gone += more_gone
        first_picks = picks
        _funnel("checked", [p.url for p in picks])
        few = len(picks) < MIN_RESULTS and source == "web" and llm.available()
        # enough checked offers, but every one from one store: the shopper wants a choice of stores (mahdy
        # 2026-12-10), so the round in other stores runs by itself while there's time for it, else it's the button
        # (with only 1-3 offers it stays the button: that round costs ~1 min and ~10 LLM calls, PR #36)
        # (two stores too: furniture answers came from 2 shops while the web had many more, mahdy 2026-12-14)
        one_store = not few and bool(picks) and len({trust.domain(p.url) for p in picks}) <= FEW_STORES \
            and source == "web" and llm.available()
        # every offer of one brand, the shopper having named none (an open "برفان رجالي في حدود 1500" came back all
        # Lattafa, launch audit 2026-12-15): their choice is across brands too, so the same round looks for others
        one_brand = not few and bool(picks) and bool(_one_brand(picks, plan)) and source == "web" and llm.available()
        # a set or a gift of kinds the shopper named ("بتحب الميكب والبرفانات") whose offers are all of some of them
        # (live 2026-12-18: six perfumes, no makeup): the same round looks for the kinds still missing
        # (with few offers too: live 2026-12-19, 3 offers and 1 makeup for a makeup-and-perfume gift got only the
        # button)
        one_store = one_store or one_brand or (bool(picks) and bool(_missing_kinds(picks, plan)) and source == "web"
                                               and llm.available())
        varied_now = one_store and SEARCH_TARGET - (time.monotonic() - t0) >= WIDEN_MIN
        seen_urls = {_page_id(p.url) or p.url for p in pool}
        if (few or one_store) and picks and not varied_now:
            # some checked offers: the answer comes now, and the shopper decides whether another round in other
            # stores (about a minute, 2-6 web searches and ~10 LLM calls) is worth waiting for: a button
            more = {"plan": {k: v for k, v in plan.items() if k not in ("check_hits", "reply", "answer")},
                    "raw": raw, "want": want, "options": options, "minp": minp, "maxp": maxp, "codes": codes,
                    "seen": sorted(seen_urls)[:300], "found": [p.to_dict() for p in picks]}
        if few and not picks and not shelf_all or varied_now:
            if varied_now:
                log.info("agent: every offer is from %s (brand %r): one more round in other stores",
                         sorted({trust.domain(p.url) for p in picks}), _one_brand(picks, plan))
            # nothing at all to show (and no checked price page in the budget either): a shopper with an empty page leaves, so look in other stores before answering
            tw, times = time.monotonic(), dict(TIMES)
            try:
                extra, more_unchecked, more_gone, judged = await asyncio.wait_for(
                    _widen(plan, raw, picks, seen_urls, want, options, minp, maxp, codes),
                    min(WIDEN_DEADLINE, max(WIDEN_MIN, SEARCH_TARGET - (time.monotonic() - t0))))
            except Exception as e:  # (a time-out too) the first round's results still stand
                log.warning("agent: widening failed: %s: %s", type(e).__name__, e)
                extra, more_unchecked, more_gone, judged = [], [], 0, 0
            TIMES.clear()
            TIMES.update(times, widen=round(time.monotonic() - tw, 1))
            picks = picks + extra
            unchecked += more_unchecked
            gone += more_gone
            pool_size += judged
        _label_other_models(picks, raw)
        summary = _honest_summary(summary, picks)
        if widened := len(picks) - len(first_picks):
            summary += f" (دورت كمان في متاجر تانية ولقيت {count_ar(widened, 'عرض')} زيادة.)"
        if gone:
            summary += (f" (شلت {count_ar(gone, 'عرض')} لما فتحت {_its_page(gone)}: خلصان أو {options} مش متاح فيه.)"
                        if options else f" (شلت {count_ar(gone, 'عرض')} {_found_sold_out(gone)}.)")
        if options and any(p.option_ok is None for p in picks):
            summary += f" اللي مكتوب عليه \"اتأكد من {options}\" صفحته مبتقولش إذا كان متاح ولا لا."
    elif shown_first:
        seen_ids = {_vid(p) for p in shown_first}
        picks = shown_first + [p for p in picks if _vid(p) not in seen_ids]
    await _steer_soon()
    if steered := _take_steer(plan, searched=True):  # added while the offers were checked: judged again against it
        plan, raw, before = steered, steered.get("request") or raw, options
        _drop(alts)  # (looked up for the request as it was)
        alts = None
        codes, want, minp, maxp, options, vkey = _search_terms(plan, raw, budget_text)
        shown_ledger.changed(_wanted_words(plan, raw), **_kind_gate(plan, raw), best_from=_best_class(plan, raw))
        _, picks, summary, _, again = await _judge(picks, plan, raw, minp, maxp, codes, web_queries, vkey)
        follow_ups = again or follow_ups
        picks = list({id(p): p for p in picks}.values())
        if options != before and picks and VERIFY_PICKS:  # a size/color now asked for: each page says if it's there
            picks, more_unchecked, more_gone = await checked_only(picks, options)
            unchecked += more_unchecked
            gone += more_gone
        _label_other_models(picks, raw)
        summary = _honest_summary(summary, picks)
        if source == "web" and llm.available() and 0 < len(picks) < MIN_RESULTS:
            more = {"plan": {k: v for k, v in plan.items() if k not in ("check_hits", "reply", "answer")},
                    "raw": raw, "want": want, "options": options, "minp": minp, "maxp": maxp, "codes": codes,
                    "seen": sorted({_page_id(p.url) or p.url for p in pool})[:300],
                    "found": [p.to_dict() for p in picks]}
        else:
            more = None
    if (steer := STEER.get()) is not None:
        steer.closed = True  # the answer is final now: a later addition is the shopper's next turn
    if shelf_ranked and len(picks) >= MIN_RESULTS and _wants_variety(plan):
        # a choice across brands: our checked price pages' other brands in the budget join an answer of one or two
        try:
            shelf = await shelf_ranked
        except Exception:  # (cancelled) as they were
            shelf = shelf_firsts(shelf_all, plan)[:SHELF_MAX]
        brands = {_brand(p.title) for p in picks}
        add, seen_brands = [], set()
        for p in shelf:
            b = _brand(p.title)
            if b and b not in brands and b not in seen_brands and p.url not in {q.url for q in picks} \
                    and _vid(p) not in shown_ledger.refused and not shown_ledger.unfit(p.title) and (maxp is None or _paid(p) <= maxp) and (minp is None or _paid(p) >= minp):
                seen_brands.add(b)
                add.append(p)
        if add and len(brands - {""}) < 3:
            add = add[:VARIETY_ADD]
            picks = picks + add
            summary += " " + _shelf_note(len(add), minp, maxp)
    elif shelf_ranked and len(picks) < MIN_RESULTS:  # never an empty or thin answer while /p has fitting products
        try:
            shelf = await shelf_ranked
        except Exception:  # (cancelled) as they were
            shelf = shelf_firsts(shelf_all, plan)[:SHELF_MAX]
        have_urls = {p.url for p in picks}
        # (never one the judge turned down in this search: live 2026-12-19, an old Dell Latitude it judged out came
        # back from the price pages)
        add = [p for p in shelf if p.url not in have_urls and _vid(p) not in shown_ledger.refused
               and not shown_ledger.unfit(p.title)
               and (maxp is None or _paid(p) <= maxp) and (minp is None or _paid(p) >= minp)][:SHELF_MAX - len(picks)]
        if add:
            was_empty = not picks
            picks = picks + add
            summary = (_honest_summary("", picks) if was_empty else summary) + " " + _shelf_note(len(add), minp, maxp)
            more = None if was_empty else more
    else:
        _drop(shelf_ranked)
    if plan.get("wants_best"):  # (now, not below: their cheaper offers are looked up too)
        picks = picks + shown_ledger.keep(picks, minp, maxp)
    if plan.get("wants_best") and shelf_all and (add := _more_models(picks, shelf_fits(), plan)):
        summary = summary if "صفحات الأسعار" in (summary or "") else \
            (summary if picks else _honest_summary("", add)) + " " + _shelf_note(len(add), minp, maxp)
        picks = picks + add
    if lookup and picks:
        tl, times = time.monotonic(), dict(TIMES)
        try:
            # (a model that joined since the first look: from our price pages, another round)
            new = [p for p in picks if not any(_same_product(p.title, q.title, devices) for q in based)]
            if new:
                have = {t.url for t in twins}
                twins = twins + [t for t in await asyncio.to_thread(_twins, new, list(pool) + list(products), devices)
                                 if t.url not in have]
            cheaper, twins = await _cheapest_of_models(picks, [], minp, devices, strict, options, known=twins, tried=tried)
        except Exception as e:  # never costs the answer
            log.warning("agent: cheaper offers of the models shown: %s: %s", type(e).__name__, e)
            cheaper = []
        TIMES.update(times, cheaper=round(time.monotonic() - tl, 1))
        picks = picks + [p for p in cheaper if not shown_ledger.unfit(p.title)]
        if cheaper and not plan.get("wants_best"):  # (best_compare orders those)
            _cheapest_takes_the_rank(picks, devices)
            summary = _honest_summary(summary, picks)
    # every offer already on the shopper's screen stays, unless its page or the judge proved it wrong since (a judge
    # that failed or ran out of time proves nothing): live 2026-12-02, a fridge shown then "0 مناسب", earbuds at 832
    # and 999 shown then an answer without them
    picks = [p for p in picks if not shown_ledger.contradicts(p.title)]
    if kept := shown_ledger.keep(picks, minp, maxp):
        log.info("agent: %d offers already shown kept in the answer", len(kept))
        was_empty = not picks
        picks = picks + kept
        if was_empty:
            summary = _honest_summary("", picks)
    if len([p for p in picks if not p.alternative]) < MIN_RESULTS:
        # the model they named is nowhere, or only one or two offers of it: the same brand's other models (our price
        # list's and those this search found), checked on their pages and marked as alternatives, after the exact ones
        most = OTHER_MODELS_MAX if not picks else OTHER_MODELS_WITH
        to = time.monotonic()
        try:
            if alts is not None:  # (started while the offers were checked)
                taken = {p.url for p in picks} | {_vid(p) for p in picks}
                others = [p for p in await alts if p.url not in taken and _vid(p) not in taken][:most]
            else:
                others = await _other_models_instead(raw, plan.get("request") or raw, minp, maxp, options,
                                                     found=_dedupe(products), have=picks, most=most)
        except Exception as e:  # never costs the answer
            log.warning("agent: other models failed: %s: %s", type(e).__name__, e)
            others = []
        TIMES["other_models"] = round(time.monotonic() - to, 1)  # what the shopper waited for them after the checks
        if others:
            picks = picks + others
            summary = _honest_summary(summary if len(picks) > len(others) else "", picks)
    else:
        _drop(alts)  # enough offers of the model itself after all
    picks = [p for p in picks if not shown_ledger.contradicts(p.title)]  # (the price pages' and other models' too)
    _label_other_models(picks, raw)
    picks, perfume_note = _perfume_line_up(picks, raw, plan)
    if perfume_note and perfume_note not in (summary or ""):
        summary += perfume_note
    if set_kinds(plan):
        # a set's kinds cost very different amounts (a 150 EGP tie, a 1,800 EGP gift set): each kind is compared
        # with itself only, and no one typical price applies (live 2026-12-02: one result for suit accessories)
        groups: dict[str, list[Product]] = {}
        for p in picks:
            groups.setdefault(p.kind or "", []).append(p)
        for g in groups.values():
            _flag_price_outliers(g)
        picks = [p for g in groups.values() for p in g]
    else:
        _flag_price_outliers(picks, None if fit_order(plan) else typical, one_product=_one_product(plan, codes))
    await asyncio.to_thread(_flag_copies, picks, list(pool) + list(products))
    await _new_only(picks, budget_text or raw)
    picks, over = _keep_budget(picks, minp, maxp)
    picks = _shown_varied(_ordered(picks, options), plan)
    if wanted_places := [x for x in plan.get("places") or [] if isinstance(x, str)]:
        picks, place_line = await _branches_first(picks, wanted_places)
        summary = f"{summary} {place_line}".strip() if place_line and place_line not in (summary or "") else summary
    elif plan.get("near_me") and picks:
        summary = f"{summary or ''} {NEAR_ME_LINE}".strip()
    _flag_other_day(picks)
    _note_menu_prices(picks)
    if (line := _budget_line(picks)) and line not in (summary or ""):
        summary = (summary or "") + line
    stretch = []
    if not picks and maxp is not None:
        # nothing in the budget: the nearest of that kind a little over it, from our checked price pages, so the
        # shopper doesn't leave empty-handed (live 2026-12-07: "لابتوب للدراسة والبرمجة تحت 25000" answered 0, no
        # other choice shown). Each is an alternative marked "a bit over your budget", never mixed with fits
        stretch = await asyncio.to_thread(_over_budget_shelf, plan, raw, maxp)
        _label_other_models(stretch, raw)
        if not stretch:  # none of our pages: the offers this search found a little over it, judged and checked
            # (live 2026-12-19: "أرخص شوية" under the cheapest automatic 8 kg washer answered nothing, a Fresh one 6%
            # over it among the offers)
            stretch = await _over_budget_found(products, plan, raw, minp, maxp, codes, web_queries, vkey, options)
        picks = _ordered(stretch)
    if (not picks or stretch) and (minp is not None or maxp is not None):  # (stretch: only when none fit)
        # said first and plainly: nothing of what they asked for in their budget (never an accessory or another
        # kind to fill the page, live 2026-12-04: a laptop table shown for "لابتوب تحت 20000")
        summary = (f"مالقيناش عرض مناسب لطلبك في ميزانيتك ({_budget_text(minp, maxp)}) واتأكدنا من سعره وتوفره من "
                   "صفحة المتجر دلوقتي." + (" اللي لقيناه من النوع ده سعره فوق ميزانيتك، ومكتوب تحت."
                                             if over and not stretch else "")
                   + (f" {STRETCH_NOTE.format(n=len(stretch))}" if stretch else "") + (f" {summary}" if summary else ""))
    review_failed = bool(review.get("failed")) and not picks
    if review_failed and (minp is not None or maxp is not None):  # (what the price alone settles is said first)
        summary = f"{summary} {REVIEW_FAILED}".strip()
    elif review_failed:  # not "0 fit": we couldn't look at them (main shows an earlier answer to it, if any)
        summary = REVIEW_FAILED
    elif not picks and unchecked:  # the judge found fitting offers, but no page confirmed one: not "0 fit" either
        summary = f"{_unconfirmed_line(unchecked, options)} {summary}".strip()
    elif not picks and not re.sub(r"\([^)]*\)", "", summary or "").strip():  # (only "removed N sold out" said)
        # never an empty answer with no word on why (live 2026-12-10: sneakers size 46, "reviewed 50" and nothing else)
        summary = (NOTHING_FIT.format(what=f" و{options} متاح فيه" if options else "") + " " + (summary or "")).strip()
    if shelf_all:  # "ضفتلك 5 من صفحات الأسعار" over the price pages' offers still shown (live 2026-12-19: 5 said, 1
        # shown, the others ruled out since)
        summary = _shelf_note_count(summary, sum(p.url in {q.url for q in shelf_all} for p in picks), minp, maxp)
    if not picks:  # lines about cards that went since (narrower-kind alternatives, live 2026-12-19: "دي أقرب بدائل ليه،
        # أرخصها 2,310" over an empty answer) never stay
        summary = _without_card_lines(summary)
        if plan.get("near_me"):
            summary = f"{summary or ''} {NEAR_ME_NONE}".strip()
    # noon doesn't answer our crawler, so its prices can't be checked: the products of its public sitemaps that fit
    # are shown apart, as links without a price (app/noon_index.py)
    # "أحسن موبايل": the top models side by side, not only a list (asked while noon's links are looked up)
    compare_task = asyncio.create_task(best_compare(picks, plan, twins)) if plan.get("wants_best") and picks else None
    _drop(fast)  # the index's preview: the full answer replaces it now
    if noon_for == (json.dumps(plan.get("product"), sort_keys=True, default=str), tuple(codes),
                    plan.get("request") or raw):
        noon = await noon_task or []
    else:  # the shopper changed the request while we searched
        _drop(noon_task)
        noon = await asyncio.to_thread(_db_safe, noon_index.links, plan.get("product"), codes, None,
                                       plan.get("request") or raw) or []
    tc = time.monotonic()
    compare = await compare_task if compare_task else None
    if compare_task:
        TIMES["compare"] = round(time.monotonic() - tc, 1)  # what the shopper waited for it after noon's links
    if compare_task:  # the comparison ordered the models strongest first: the list and its first line follow it
        picks = _show_order(picks)
        summary = (summary or "").replace("فدي مرتبة بالسعر بس واتأكد", "فاتأكد")  # (it isn't: best_compare's order)
        if (m := _LEAD.match(summary or "")) is not None:
            summary = f"{_honest_summary('', picks)} {summary[m.end():]}".strip()
    used = llm.usage()
    _funnel("shown", [p.url for p in picks])
    return {
        "mode": "llm", "source": source, "timings": dict(TIMES),
        "compare": compare,
        "store_funnel": store_funnel(),
        "judged_out": judged_out,  # offers the judge left out (the live check prints them; not sent to the page)
        "noon": noon,
        "more_stores": bool(more),  # the page offers "search more stores" (main keeps `_more` for that, server side)
        "_more": more,
        "llm_usage": {"calls": used["calls"], "tokens": used["tokens"], "by_step": dict(used["by_step"])},
        "web_searches": websearch.usage(),
        "llm_pages": llm_pages(),
        "page_reads": page_reads(),
        "first_results": len(shown_first),
        "understood": plan.get("understood", ""),
        "request": plan.get("request") or raw,
        "steered": plan.get("steered") or [],  # what the shopper added while it searched (applied to this answer)
        "suggested_products": _found_suggestions(plan, picks),
        "queries": searched if source == "web" else queries,
        "from_catalog": len(stocked),
        # what the index and our price pages were asked for, and gave (the live check shows it)
        "index": {**({"fallback": review["fallback"]} if review.get("fallback") else {}),
                  "product": plan.get("product"), "need_based": plan.get("need_based"), "indexed": len(indexed),
                  "price_pages": len(shelf_all or [])},
        "requirements": plan.get("requirements", []),
        "options": options,
        "max_price": maxp, "min_price": minp,
        "summary": summary,
        "review_failed": review_failed,
        "over_budget": over[:4],  # left out after their page showed a price over the budget (named on the page)
        "suggestions": follow_ups,
        "candidates_checked": pool_size,
        "sold_out_dropped": gone,
        "results": [p.to_dict() for p in picks],
        "unchecked": unchecked,  # offers whose price we couldn't confirm on their own page: never shown (kept for the logs)
        "store_errors": errors,
    }


VARIETY_ADD = 4  # other brands' offers from our price pages added to an answer of one or two brands
SHELF_MAX = 8  # offers of our checked product pages added to an answer with a budget
SHELF_POOL = 20  # ... chosen from this many of them (by the asked feature, when a model can)

COMPARE_MAX = 4  # models side by side in a "best of a kind" answer's comparison
BEST_MODELS = 6   # models an answer to "أحسن موبايل" has at least, when our price pages have them
BEST_TOP = 4      # models of the top of the range on our price pages that always join it
COMPARE_POOL = 12  # models of the list the comparison call orders (strongest first) before the top ones are compared
COMPARE_PROMPT = """A shopper in Egypt asked: {request}
We found these products in the stores (prices already checked, shown to the shopper by us):
{items}
1. "scores": for EVERY product number three whole numbers from 0 to 100, on one scale for the whole list:
[main, second, rest]. main = how strong it really is at what this kind of product is for (a phone, tablet or laptop: the
real speed of its chip, from benchmarks you know, not the chip's name or how new it is; an appliance: capacity and
technology). second = the next thing shoppers look at (a phone: real photo quality, not the megapixels). rest = screen,
battery, charging, build, updates. The specs written beside a product are its store page's. "chip not written" means only
that the page didn't say it: fill it in from what you know of that model, never score it lower for it.
"order": the product numbers from the highest scores to the lowest.
2. "rows": compare the first {n} products of your order. {rows} Each row is a list: the row name, then
one very short Egyptian Arabic cell (a few words) per product, in YOUR order. If you don't know, write "؟".
NEVER write a price, a price range, a discount or a store: we add the checked prices ourselves.
3. "pick": one short Egyptian Arabic sentence: which one to get for what use, by name, no prices.
Reply JSON exactly like: {{"scores": {{"1": [70, 60, 65], "2": [40, 50, 55], "3": [85, 80, 75]}}, "order": [3, 1, 2], "rows": [["المعالج", "cell for product 3", "cell for product 1"]],
"pick": "..."}}"""


ROWS_ASK = """3-5 rows that matter most for this kind of product and request."""
# the pages' own specs make the table's other rows: the model adds only what each one is good for
USE_ROW = "مناسب لـ"
ROWS_ASK_USE = f"""ONE row only, "{USE_ROW}": what each is best for in daily life, from its specs (no numbers)."""
SPEC_PAGES_MAX = 6       # pages opened for the models whose chip no opened page gave, two of a model at most
SPEC_PAGES_DEADLINE = 6


_GB = re.compile(r"(\d{1,4})\s*(?:GB|جيجابايت|جيجا بايت|جيجا|TB|تيرا)", re.I)


def _memory(title: str) -> str:
    """"12 جيجا رام / 256 جيجا" from a device's title ("Redmi Note 15 Pro , 256 GB , 12 GB"), '' when it says none."""
    sizes = []
    for m in _GB.finditer(title or ""):
        n = int(m.group(1)) * (1024 if re.match(r"TB|تيرا", m.group(0)[len(m.group(1)):].strip(), re.I) else 1)
        sizes.append(n)
    ram = [n for n in sizes if n <= 24]
    disk = [n for n in sizes if n >= 32]
    if not disk:
        return ""
    store = f"{max(disk) // 1024} تيرا" if max(disk) >= 1024 else f"{max(disk)} جيجا"
    return f"{ram[0]} جيجا رام / {store}" if ram else store


# words one store writes in a phone's name and another leaves out ("Galaxy A56" / "A56", "Xiaomi Redmi" / "Redmi")
_UMBRELLA = re.compile(r"\b(?:xiaomi|galaxy|apple)\b")


_PHONE_MAKER = re.compile(r"\b(?:samsung|xiaomi|redmi|poco|oppo|realme|honor|huawei|infinix|tecno|itel|nokia|vivo|oneplus|"
                          r"apple|iphone|ipad|motorola|google|nothing|lenovo|hmd|zte|alcatel|blackview|doogee)\b")
_COMPUTER = re.compile(r"\b(?:core\s*(?:ultra\s*)?i?[3579]|i[3579]-\d|intel|ryzen|celeron|pentium|xeon|rtx|gtx|laptop|notebook|"
                       r"thinkpad|ideapad|macbook|chromebook)\b|لابتوب|لاب توب", re.I)


@functools.lru_cache(maxsize=4000)
def device_model(title: str) -> str:
    """Which phone or tablet a title is, the same for every store's way to write it, color and memory ("OPPO Reno16F
    Dual SIM, 256GB" / "Oppo Reno 16F" -> "opporeno16f"); '' when it doesn't say clearly. The 4G and the 5G of one
    name are two phones, so the network is part of it when the title gives it (_same_device)."""
    if a := _device_attrs(title):
        name = re.sub(r"[^a-z0-9+]", "", _UMBRELLA.sub("", f"{a['brand']} {a['line']}".lower()))
        if re.search(r"\d", name):
            return name
    return ""


def _device_attrs(title: str) -> dict | None:
    """The brand and the line in a phone's or tablet's title (catalog.guess_attrs), also when it is in Arabic, gives no
    memory ("Samsung Galaxy A57 5G": live 2026-12-23, shown at 37,770 with another store's 31,999 never looked at) or
    says its brand twice ("Realme هاتف realme 16 Pro")."""
    if _COMPUTER.search(title or "") or not _PHONE_MAKER.search(_fold(english_words(title or "") + " " + (title or ""))):
        return None  # (a laptop's line comes with many processors: only its own code names it, _same_product)
    text = re.split(r"\s*(?:\bwith\b|\s\+\s|هدية|هديه)", title or "", flags=re.I)[0]  # ("... X8 Pro 5G with free gift Mi watch")
    if re.search(r"[\u0600-\u06ff]", text):
        text = english_words(text)
    text = re.sub(r"(\d)\s+(gb|tb)\b", r"\1\2", text, flags=re.I)
    for section in ("phones", "tablets"):
        if a := catalog.guess_attrs(text, section) or catalog.guess_attrs(text + ", 256GB", section):
            line = re.sub(rf"^(?:{re.escape(a['brand'])}\s+)+", "", a["line"], flags=re.I)
            if re.search(r"\d", line):
                return {**a, "line": line}
    return None


def _device_name(title: str) -> str:
    """"Samsung Galaxy A57" from "Samsung Galaxy A57 5G Android Smartphone, 256GB Storage, 8GB RAM": a column's name."""
    a = _device_attrs(title)
    return f"{a['brand']} {a['line']}" if a else _short_name(title)


def _network(title: str) -> str:
    return "5g" if re.search(r"\b5g\b", title or "", re.I) else "4g" if re.search(r"\b(?:4g|lte)\b", title or "", re.I) \
        else ""


def _same_device(a: str, b: str) -> bool:
    """Two titles of one phone or tablet, whatever the color and the memory."""
    na, nb = _network(a), _network(b)
    return bool(device_model(a)) and device_model(a) == device_model(b) and not (na and nb and na != nb)


def _same_product(a: str, b: str, devices: bool = True) -> bool:
    """Two titles of one product at two stores: the same phone or tablet (`devices`), or anything else both titles name by
    the same long model code ("RDSG420M20SXBEG", a laptop's "15-fd0231ne": one code, one set of parts). A used one is
    never the new one's cheaper offer."""
    (ua, ca, ma), (ub, cb, mb) = _identity(a), _identity(b)
    if ua != ub:
        return False
    if devices and (device_model(a) or device_model(b)):
        return _same_device(a, b)
    return bool(ca & cb) and not (ma and mb and ma != mb)


@functools.lru_cache(maxsize=4000)
def _identity(title: str) -> tuple[bool, frozenset[str], str]:
    """(it says it's used, its long model codes, its memory), read once a title: hundreds are compared in a search."""
    from . import pages  # (pages imports this module)
    return pages.said_used(title), frozenset(model_codes(title or "")), _memory(title)


def _model_keys(p: Product, plan: dict) -> set[str]:
    """Which model an offer is, whatever language its title is in ("Samsung Galaxy A56" / "سامسونج جالكسي A56")."""
    code = next((w for w in re.findall(r"[a-z0-9]+", english_words(p.title).lower())
                 if re.search(r"[a-z]", w) and re.search(r"\d", w) and not re.fullmatch(r"\d+(?:gb|tb|g|mah|w|hz)", w)),
                "")
    return {_model_key(p.title, plan)} | ({_brand(p.title) + code} if code else set()) \
        | ({"=" + d} if (d := device_model(p.title)) else set())


def _other_network(p: Product, offers: list[Product]) -> bool:
    """The 4G phone of a name whose offers here are the 5G one ("Galaxy A17"), or the other way."""
    n = _network(p.title)
    return bool(n) and any(_network(o.title) not in ("", n) for o in offers)


STRENGTH = (0.5, 0.25, 0.25)  # what each of the comparison's scores weighs: the chip, the camera, the rest
CLASS_WEIGHT = 0.2  # ... and the class the market sells it in (its price among the others'), the model may not know it


def _by_strength(got: dict, pool: list[Product]) -> list[int] | None:
    """The products' places strongest first, from the model's scores; None when it didn't score them all. (An order
    asked for alone followed the list it was given: live 2026-12-23, a Snapdragon 6s Gen 4 above a Galaxy A57.)"""
    said = got.get("scores")
    if isinstance(said, list):
        said = {str(i): x for i, x in enumerate(said, 1)}
    if not isinstance(said, dict):
        return None
    prices = sorted(_paid(p) for p in pool)
    total = []
    for i, p in enumerate(pool, 1):
        x = said.get(str(i))
        if not isinstance(x, list) or len(x) < 3 or not all(isinstance(n, (int, float)) and 0 <= n <= 100 for n in x[:3]):
            return None
        rank = prices.index(_paid(p)) / max(1, len(pool) - 1) * 100
        total.append((1 - CLASS_WEIGHT) * sum(w * n for w, n in zip(STRENGTH, x)) + CLASS_WEIGHT * rank)
    log.info("agent: strength %s", [(_short_name(p.title), said[str(i)], round(t))
                                    for i, (p, t) in enumerate(zip(pool, total), 1)])
    return sorted(range(len(pool)), key=lambda i: -total[i])


def _order_index(got: dict, n: int) -> list[int]:
    """The model's order as 0-based places of the products it was sent, each once; the ones it left out after."""
    out: list[int] = []
    for x in got.get("order") or []:
        try:
            i = int(x) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in out:
            out.append(i)
    return out + [i for i in range(n) if i not in out]


def _more_models(picks: list[Product], shelf: list[Product], plan: dict) -> list[Product]:
    """The price pages' other models for "أحسن موبايل" when fewer than BEST_MODELS were confirmed: a comparison of two
    is no choice (live 2026-12-23: 14 offers whose pages didn't open in time left 2 phones, while our price pages had
    13 in the budget), and the pages' BEST_TOP always (live 2026-12-23: a Xiaomi 17T in one answer and not in the next,
    the judge having enough phones without it). One offer a model, in the shelf's order (the planner's picks, then the
    dearest)."""
    seen: list[set[str]] = []
    for p in picks:
        if not p.alternative and not any(_model_keys(p, plan) & k for k in seen):
            seen.append(_model_keys(p, plan))
    out: list[Product] = []
    # (the top by price, whatever the planner suggested: its picks come first in the shelf)
    tops = {id(p) for p in _top_first(_varied(shelf, {**plan, "need_based": True}, 1), plan)[:BEST_TOP]}
    for p in [p for p in shelf if id(p) in tops] + [p for p in shelf if id(p) not in tops]:
        if len(seen) >= BEST_MODELS and id(p) not in tops:
            break
        k = _model_keys(p, plan)
        if not any(k & s for s in seen):
            seen.append(k)
            out.append(p)
    return out


async def _model_specs(models: list[list[Product]], twins: list[Product] | None = None) -> list[dict]:
    """Each compared model's specs, from all its offers' pages (one store writes the charger, another doesn't), and
    from other stores' pages of the same model (`twins`, never shown for it). The price checks read most of those
    pages; for a model whose chip none gave (live 2026-12-23: a Galaxy A57 whose only page didn't say it came sixth,
    under slower phones) up to two more are opened, a few at once and not for long."""
    pages = [[(p.url, p.title) for p in o + [t for t in twins or [] if _same_device(t.title, o[0].title)]]
             for o in models]

    def read(i: int) -> dict:
        return devicespecs.merged([_SPECS_KEPT.get(u) for u, _ in pages[i]])
    asks = []
    for i, urls in enumerate(pages):
        if not read(i).get("chip"):
            asks.append([x for x in dict.fromkeys(urls) if x[0] not in _SPECS_KEPT and not refusing(x[0])][:2])
    # (every model's first page before any second one)
    todo = [a[n] for n in range(2) for a in asks if len(a) > n][:SPEC_PAGES_MAX]
    if todo:
        async def one(client, sem, url: str, title: str) -> None:
            _, html = await _fetch_page(client, sem, url)
            await asyncio.to_thread(_specs_on_page, url, title if _GB.search(title) else title + " 1GB", html)
        async with netguard.guarded_client() as client:
            sem = asyncio.Semaphore(4)
            await _within(SPEC_PAGES_DEADLINE, [one(client, sem, u, t) for u, t in todo])
    return [read(i) for i in range(len(models))]


CHEAPER_PER_MODEL = 2   # offers of a shown model at a lower listed price, opened to confirm it
CHEAPER_MAX = 14        # ... for the whole answer
CHEAPER_SANE = 0.6      # a listing under this share of the model's price is another thing (a part, a used one)


def _model_words(title: str) -> str:
    """What finds a model's other offers in our price list: its number with the word before it when it's digits only
    ("note 17"), alone when it has letters ("a57", "16f" for "Reno16F" and "Reno 16F")."""
    if not device_model(title or ""):  # its long code, as the title writes it
        codes = model_codes(title or "")
        return next((w for w in re.findall(r"[a-z0-9-]{7,}", (title or "").lower()) if w.replace("-", "") in codes), "")
    words = re.findall(r"[a-z0-9]+", english_words(title or "").lower())
    for i, w in enumerate(words):
        if re.search(r"\d", w) and w not in ("5g", "4g") and not re.fullmatch(r"\d+(?:gb|tb|g|mah|mp|w|hz)", w):
            if w.isdigit():
                return f"{words[i - 1]} {w}" if i else ""
            return re.sub(r"^[a-z]{3,}(?=\d+[a-z])", "", w)
    return ""


def _twins(picks: list[Product], found: list[Product], devices: bool = True) -> list[Product]:
    """Every other offer we know of the products shown (_same_product), in any store: this search's own and our price
    list's, one database read. Listed prices, not checked: never shown as they are."""
    models = [t for t in dict.fromkeys(p.title for p in picks if not p.alternative)
              if (devices and device_model(t)) or model_codes(t)]
    words = list(dict.fromkeys(w for t in models if (w := _model_words(t))))
    listed: list[Product] = []
    now = time.time()
    for i in range(0, min(len(words), 16), 8):
        for r in _db_safe(db.catalog_like, words[i:i + 8], market.current().code, now - catalog.FRESH_HOURS * 3600, 300,
                          now - catalog.FOUND_DAYS * 86400) or []:
            p = Product(store=r["store"], title=r["title"], price=r["price"], url=r["url"], image=r["image"] or None,
                        old_price=r["old_price"])
            if r.get("trust") is None and r.get("category") != db.FOUND:
                p.trusted, p.trust_score, p.trust_signals = True, 100, ["متجر مشهور"]
            else:
                p.trusted, p.trust_score = trust.is_known(r["url"]), r.get("trust")
            listed.append(p)
    for w in words[:16]:
        listed += shelf.find(w)
    have, out = {p.url for p in picks}, {}
    names = {d for t in models if devices and (d := device_model(t))}
    codes = frozenset().union(*(_identity(t)[1] for t in models))
    for p in listed + found:
        if not (device_model(p.title) in names or _identity(p.title)[1] & codes):
            continue  # (most rows: no need to compare them with each model)
        if p.url and p.url not in have and p.price and p.in_stock is not False and not p.condition \
                and (p.trusted or (p.trust_score or 0) >= MIN_TRUST) and not is_accessory(p.title) \
                and any(_same_product(p.title, t, devices) for t in models):
            if p.url not in out or _paid(p) < _paid(out[p.url]):
                out[p.url] = p
    return list(out.values())


def _asks_memory(options: str, plan: dict) -> bool:
    """The shopper named a storage, a memory or an option. The planner's other conditions ("price between 20000 and
    40000 EGP", "well-known brand") are true of every offer of a phone, so they don't keep its cheaper one out (live
    2026-12-23: a Galaxy A57 shown at 37,770 with 31,999 on Amazon)."""
    said = " ".join([str(plan.get("request") or ""), *map(str, plan.get("requirements") or [])])
    return bool(options or re.search(r"\d\s*(?:gb|tb|جيجا|تيرا)|\b(?:ram|storage|memory)\b|\bرام(?:ات)?\b|مساح|تخزين|ذاكر", said, re.I))


def _cheaper_twins(picks: list[Product], twins: list[Product], lo=None, devices: bool = True,
                   strict: bool = False) -> list[Product]:
    """The twins listed under what we'd show their model at, the cheapest of each model first. Under the shopper's
    floor (`lo`), or when the shopper named conditions (`strict`), only with the same memory: a smaller one there is
    another class, the same phone cheaper is not."""
    out, done = [], []
    for p in sorted((p for p in picks if not p.alternative and not _doubtful(p)), key=_paid):
        if any(_same_product(p.title, d, devices) for d in done):
            continue
        done.append(p.title)
        better = [t for t in twins if CHEAPER_SANE * _paid(p) <= _paid(t) < _paid(p) - 1 and not refusing(t.url)
                  and _same_product(t.title, p.title, devices)
                  and (not (devices and device_model(p.title)) or _memory(t.title) == _memory(p.title) != ""
                       or not strict and (lo is None or _paid(t) >= lo))]
        out.append(sorted(better, key=_paid)[:CHEAPER_PER_MODEL])
    return [b[n] for n in range(CHEAPER_PER_MODEL) for b in out if len(b) > n][:CHEAPER_MAX]


async def _cheapest_of_models(picks: list[Product], found: list[Product], lo=None, devices: bool = True,
                              strict: bool = False, options: str = "", known: list[Product] | None = None,
                              tried: list[Product] | None = None) -> tuple[list[Product], list[Product]]:
    """Each model shown at its lowest price among the stores we read (mahdy, 2026-12-23: a model we show must not be
    cheaper at another store without us showing it): the offers listed for less are opened, and the ones whose page
    confirms a lower price join the answer. `known`: the other offers looked up already (_twins), `tried`: the ones of
    them already opened with the results, as their page showed them (one with no confirmed price is not asked again).
    Returns (the offers to add, every known offer of those models, for their specs)."""
    twins = known if known is not None else await asyncio.to_thread(_twins, picks, found, devices)
    tried = tried or []
    good = _cheaper_twins(picks, [p for p in tried if p.verified], lo, devices, strict)
    opened = {p.url for p in tried}
    ask = _cheaper_twins(picks + good, [t for t in twins if t.url not in opened], lo, devices, strict)
    log.info("agent: %d other offers of the models shown, %d opened with the results, %d more listed cheaper",
             len(twins), len(opened), len(ask))
    if ask:
        got, _, _ = await checked_only([_replace(p) for p in ask], options, quick=True)
        good += _cheaper_twins(picks + good, got, lo, devices, strict)  # (against the price their page shows now)
    log.info("agent: cheaper and confirmed: %s", [(p.store, _paid(p), p.title[:40]) for p in good])
    return good, twins


PER_DEVICE = 3     # offers of one phone checked for a request that is a choice of phones: its cheapest ones
PER_DEVICE_BEST = 2  # ... and for "أحسن موبايل", which compares many phones (a cheaper offer elsewhere is still opened)
TWINS_WITH = 6     # cheaper offers opened together with the results, the rest after them


def _per_device(plan: dict) -> int:
    return PER_DEVICE_BEST if plan.get("wants_best") else PER_DEVICE


def _spares(shown: list[Product], picks: list[Product], per: int = PER_DEVICE) -> tuple[list[Product], list[Product]]:
    """(the offers to check, the dearer offers of a phone that has `per` cheaper ones): opening ten pages of one
    Galaxy A56 cost the small server half a minute and gave the shopper nothing. A spare is checked after all when none
    of its phone's cheaper ones was confirmed, or the answer is short (_check_spares)."""
    count: dict[str, int] = {}
    spare: set[int] = set()
    for p in shown + sorted(picks, key=_paid):
        if (d := device_model(p.title)) and not p.alternative:
            count[d] = count.get(d, 0) + 1
            if count[d] > per and not any(p is q for q in shown):
                spare.add(id(p))
    return [p for p in picks if id(p) not in spare], sorted((p for p in picks if id(p) in spare), key=_paid)


def _spares_needed(spare: list[Product], confirmed: list[Product]) -> list[Product]:
    if len(confirmed) < MIN_RESULTS:
        return spare
    have = {device_model(p.title) for p in confirmed}
    return [p for p in spare if device_model(p.title) not in have]


def _cheapest_takes_the_rank(picks: list[Product], devices: bool = True) -> None:
    """In a list ranked by fit, each model stands where its best offer was ranked, with its cheapest sure offer there
    and its others after (one that had no rank after every model): the rank is the model's, not the store's."""
    groups: list[list[Product]] = []
    for p in picks:
        if p.alternative or _doubtful(p):
            continue
        g = next((g for g in groups if _same_product(g[0].title, p.title, devices)), None)
        g.append(p) if g else groups.append([p])
    last = max((p.fit_rank for p in picks if p.fit_rank is not None), default=0)
    for g in groups:
        ranks = sorted(p.fit_rank for p in g if p.fit_rank is not None)
        if len(g) < 2 or not ranks:
            continue
        for i, p in enumerate(sorted(g, key=lambda p: (_size_unsure(p), bool(p.unconfirmed), _paid(p)))):
            p.fit_rank = ranks[i] if i < len(ranks) else last + i


def _notes_match_specs(offers: list[Product], specs: dict) -> None:
    """A card's line gives no camera or battery other than the pages' (live 2026-12-23: "كاميرا 64MP" on a Xiaomi 17T
    whose page says 50)."""
    for p in offers:
        said = _specs(p.note or "")
        if any(specs.get(f) and said.get(u) and specs[f] not in said[u] for f, u in (("camera", "mp"), ("battery", "mah"))):
            p.note = None


async def best_compare(picks: list[Product], plan: dict, twins: list[Product] | None = None) -> dict | None:
    """For "أحسن موبايل من 20 لـ 40 ألف": the strongest models of the list first and the top few side by side (mahdy,
    2026-12-23: "يدور على الموبايلات الكويسة في الفئة دي ويعملي مقارنة بينهم"). The judge ranks in batches, so its order
    across them isn't a ranking of strength (live 2026-12-23: a Galaxy A35 first, a Xiaomi 17T last): one call scores
    up to COMPARE_POOL models and _by_strength orders them by its scores. With every model busy (or a judge that never answered) the class each one is
    sold in orders them: the dearest first. The list then shows one offer of each model, its cheapest sure one, before
    any model's second offer (live 2026-12-23: ten Galaxy A56 cards before another phone); the caller re-sorts by the
    fit_rank set here.
    The rows are the specs the stores' own pages write (chip, camera, battery, screen: _model_specs, no LLM), the same
    specs the order is made from, and the model's word on what each is good for. A kind of product whose pages give no
    such specs keeps the model's rows; with none usable, what the cards say. Never a price: the page adds each column's
    checked price and store from its card, so a saved answer checked again shows today's. None with fewer than 2
    models."""
    models: list[list[Product]] = []
    keys: list[set[str]] = []
    fits = [p for p in picks if not p.alternative and not _doubtful(p)]
    for p in fits:
        k = _model_keys(p, plan)
        at = next((i for i, seen in enumerate(keys) if k & seen and not _other_network(p, models[i])), None)
        if at is None:
            keys.append(k)
            models.append([p])
        else:
            keys[at] |= k
            models[at].append(p)
    if len(models) < 2:
        return None
    if not plan.get("requirements"):
        for p in fits:
            if device_model(p.title):  # its title says which phone it is and nothing else was asked for: nothing is
                # left to confirm (live 2026-12-23: a Galaxy A57 the comparison put third was shown after 22 cards)
                p.unconfirmed = False
    for offers in models:
        offers.sort(key=lambda p: (bool(p.unconfirmed), _size_unsure(p), _paid(p)))
    # the ones the judge ranked, then the dearest: past COMPARE_POOL models, those are the ones left out last
    models.sort(key=lambda o: (all(p.fit_rank is None for p in o), -_paid(o[0])))
    rest = models[COMPARE_POOL:]
    models = models[:COMPARE_POOL]
    pool = [o[0] for o in models]
    got: dict = {}
    n = min(COMPARE_MAX, len(pool))
    try:
        specs = await _model_specs(models, twins)
    except Exception as e:  # never costs the comparison
        log.warning("agent: specs for the comparison: %s: %s", type(e).__name__, e)
        specs = [{} for _ in pool]
    log.info("agent: comparing %s", [(_short_name(p.title), devicespecs.words(s)) for p, s in zip(pool, specs)])
    from_pages = len(devicespecs.rows(specs)) >= 2
    for offers, s in zip(models, specs):
        _notes_match_specs(offers, s)
    if llm.available():
        items = "\n".join(f"{i}. {p.title[:110]}" + (f" [{'' if s.get('chip') else 'chip not written, '}{w}]"
                                                     if (w := devicespecs.words(s)) else "")
                          for i, (p, s) in enumerate(zip(pool, specs), 1))
        try:
            got = await llm.ask_json(COMPARE_PROMPT.format(request=plan.get("request") or "", items=items, n=n,
                                                           rows=ROWS_ASK_USE if from_pages else ROWS_ASK),
                                     timeout=15, prefer="strong", step="compare")
        except Exception as e:  # (llm.LLMError, a time-out) the judge's order and what the cards say
            log.info("agent: comparison failed: %s", e)
    got = got if isinstance(got, dict) else {}
    theirs = _order_index(got, len(pool))  # (whose cells its rows are)
    order = _by_strength(got, pool) or (theirs if got.get("order") else
                                        sorted(range(len(pool)), key=lambda i: -_paid(pool[i])))
    ranked = [models[i] for i in order] + rest
    for at, offers in enumerate(ranked):
        for i, p in enumerate(offers):
            p.fit_rank = at if i == 0 else len(ranked) + at * 100 + i
    cols = [pool[i] for i in order[:n]]
    table = got.get("table") if isinstance(got.get("table"), dict) else got
    answered = table.get("rows") if isinstance(table.get("rows"), list) else []
    rows: list[list[str]] = []
    for r in answered:
        if isinstance(r, dict):  # ({"name": ..., "cells": [...]}, a shape some models answer in)
            r = [r.get("name") or r.get("label") or ""] + list(r.get("cells") or r.get("values") or [])
        if not isinstance(r, list) or len(r) < 2:
            continue
        cells = [str(c).strip()[:90] for c in r[:n + 1]]
        cells += ["؟"] * (n + 1 - len(cells))
        if not cells[0] or any(_money_amounts(c) for c in cells):  # (a price nobody checked never shows)
            continue
        said = dict(zip(theirs if got.get("order") else order, cells[1:]))
        rows.append([cells[0]] + [said.get(i, "؟") for i in order[:n]])
    real = devicespecs.rows([specs[i] for i in order[:n]])
    if len(real) >= 2:  # what the pages write; of the model's words only what each is good for, with no number in it
        mem = [_memory(p.title) for p in cols]
        rows = real + ([["الرام والمساحة"] + [m or "مش مكتوب" for m in mem]] if any(mem) else []) \
            + [r for r in rows if r[0].startswith("مناسب") and not re.search(r"\d", " ".join(r))][:1]
    pick = ""
    if got.get("pick") and rows:
        pick = str(got.get("pick") or "").strip()[:200]
        pick = "" if _money_amounts(pick) or len(real) >= 2 and _specs(pick) else shopper_text(pick, [])
    if not rows:  # no model answered: what the cards themselves say, side by side
        log.info("agent: comparison from the cards only (model answered %d rows: %s)", len(answered),
                 json.dumps(got, ensure_ascii=False)[:300])
        mem = [_memory(p.title) for p in cols]
        if any(mem):
            rows.append(["الرام والمساحة"] + [m or "؟" for m in mem])
        if any(p.note for p in cols):
            rows.append(["ليه يناسبك"] + [(p.note or "؟")[:90] for p in cols])
    if not rows:
        return None
    return {"urls": [p.url for p in cols], "names": [_device_name(p.title) for p in cols], "rows": rows[:6],
            "pick": pick, "from_pages": len(real) >= 2}


SHELF_RANK_PROMPT = """A shopper in Egypt asked: {request}
These products are in their budget and in stock, with prices checked today:
{items}
Pick up to {n} that best give what the shopper asked for (camera, battery, screen, performance...), from your own
knowledge of these models, best first. Leave out any product that doesn't really give it, or isn't the kind of product
the shopper means: fewer good picks are better than a list padded with misfits. Never mention prices or specs you are
not sure of.
Reply JSON: {{"order": [numbers of the products, best first], "why": {{"number": "one short Egyptian Arabic line on
what it gives this shopper"}}}}"""


OTHER_MODELS_MAX = 6  # other models offered when the one named is nowhere
OTHER_MODELS_WITH = 4  # ... added under one to three offers of the model named


async def _other_models_instead(raw: str, request: str, minp, maxp, options: str = "",
                                found: list[Product] | None = None, have: list[Product] | None = None,
                                most: int = 0) -> list[Product]:
    """The shopper named a model ("Galaxy A15", "Realme 12 Pro+", "iPhone 16 Pro") and no store had it at a price
    we could check, or only one or two did: the same brand's other models of that kind ("A16", "15 Pro", "16 Pro
    Max"), from our price list and from what this search found (`found`: the store search and the web, the judge
    turned them down as not the model asked for), each opened on its page just now, marked as alternatives. An
    answer of 0 or 1 offer leaves the shopper with nothing to compare (live 2026-12-02: Realme 12 Pro+ 0, iPhone 16
    Pro 1, while the stores sell the brand's newer models). `have`: the offers already in the answer (left out),
    `most`: how many to add (default OTHER_MODELS_MAX). A request naming no model (a size, a kind) gets []."""
    eng = english_words(_without_budget(request))
    if not eng or not named_model(eng):  # no model named
        return []
    fits = lambda p: (maxp is None or _paid(p) <= maxp) and (minp is None or _paid(p) >= minp)  # noqa: E731
    taken = {p.url for p in have or []} | {_vid(p) for p in have or []}
    near, sizes, seen = [], [], set()
    # this search's offers from shops we know (our price list's were already kept by their trust)
    found = [p for p in found or [] if p.trusted or trust.is_known(p.url)]
    storage = any(u in ("gb", "tb") for _, u in wanted_sizes(eng))  # the model's other storages are offered too
    shelf_exact, shelf_near = await asyncio.gather(
        asyncio.to_thread(_shelf_offers, raw, request) if storage else asyncio.sleep(0, []),
        asyncio.to_thread(_shelf_offers, raw, request, False))
    # an accessory for a model ("جراب بوكو M4 Pro") has other models' accessories as its alternatives, never the
    # phones themselves (live 2026-12-24: POCO C71 and C95 Pro phones shown as alternatives to a case); a device
    # request never gets accessories
    part = _is_part(raw) or _is_part(request)
    for p in found + shelf_exact + shelf_near:
        if p.url in seen or p.url in taken or _vid(p) in taken or not p.url or not fits(p) or _is_part(p.title) != part:
            continue
        if got := _storage_alternative(p.title, eng):
            # the very model in another storage (live 2026-12-03: "Galaxy A15 128GB" sold out or not offered at
            # every store, 0 results, while its 64GB was in stock): the nearest alternative there is
            seen.add(p.url)
            sizes.append((p, got))
        elif other_variant(p.title, eng, codes_only=True) and why_not(p.title, eng, model=False) is None:
            seen.add(p.url)
            near.append(p)
    if not near and not sizes:
        return []
    # the nearest models first: the same variant words ("Pro", "Plus"), then the price nearest the model's own offers
    # the model's own series words ("note" in "Infinix Note 60 Pro") first: its series' other models are nearer than
    # another series that shares only "Pro" (live 2026-12-22: four "Hot 60 Pro Plus" for "Infinix NOTE 60 Pro")
    wants = {w for w in eng.split() if w in VARIANTS}
    series = {w for w in eng.split() if w not in VARIANTS and not w.isdigit() and len(w) > 1}
    ref = sorted(_paid(p) for p in have or [])[len(have or []) // 2] if have else None
    near.sort(key=lambda p: (-len(series & set(english_words(p.title).split())),
                             -len(wants & set(english_words(p.title).split())),
                             abs(_paid(p) - ref) if ref else 0))
    if lettered_model(eng.split()) or _WANTS_USED.search(_fold(request)):
        # an old model, wanted used: its nearest choices are the cheapest ones, not this year's "Max" (live 2026-12-27)
        if not ref and not lettered_model(eng.split()):
            # none of it found, so no price to be near: only the same line ("S22 Ultra": the S phones and the Ultras),
            # never the brand's cheapest phones (live 2027-01-02: a new Galaxy A07s at 8,803 for a used S22 Ultra)
            line = _model_letters(eng)
            near = [p for p in near if wants & set(english_words(p.title).split()) or line & _model_letters(english_words(p.title))]
        near.sort(key=_paid)
        if not ref and lettered_model(eng.split()):  # none of it found: this year's phones at 5 times its price are no
            near = []  # choice for who wants it (live 2026-12-27: from 58,490 for an XS Max that sells around 12,000)
    if ref:  # another class of product by its price: a new 78,800 iPhone 17 next to the XS Max at 12,150
        near = [p for p in near if ref * ALT_CLASS_FLOOR <= _paid(p) <= ref * ALT_CLASS_CEIL]
    _progress("الموديل ده مش لاقيين منه عروض كفاية بسعر مؤكد، فبتأكد من أسعار أقرب بدائل ليه (نفس الموديل بسعة "
              "تانية أو موديلات قريبة من نفس الماركة)...")
    sizes.sort(key=lambda x: _paid(x[0]))
    got_of = {id(p): got for p, got in sizes}
    # another storage is checked for being in stock, not for the storage they asked (that's what it isn't)
    (same, _, _), (others, _, _) = await asyncio.gather(
        checked_only([p for p, _ in sizes[:OUTAGE_MAX]], "", quick=True) if sizes else _nothing3(),
        checked_only(near[:OUTAGE_MAX], options, quick=True) if near else _nothing3())
    out = [_mark_other_size(p, got_of[id(p)], eng) for p in same if fits(p) and id(p) in got_of]
    out += [_mark_other_model(p) for p in others if fits(p)]
    return out[:most or OTHER_MODELS_MAX]


def _model_letters(eng: str) -> set[str]:
    """The letters of the model numbers a text names: 's22 ultra' -> {'s'}, 'note 14' and '128gb' -> none."""
    return {m.group(1) for w in eng.split() if (m := re.fullmatch(r"([a-z]{1,2})\d{1,3}[a-z]?", w))}


async def _nothing3() -> tuple[list, list, int]:
    return [], [], 0


def _found_suggestions(plan: dict, picks: list[Product]) -> list[str]:
    """The models named above the results ("searched for: ..."): the planner's picks, unless none of them is among
    the results (its memory of models can be a generation old): then the models the answer does show."""
    names = plan.get("suggested_products") or []
    kind = str((plan.get("product") or {}).get("kind") or "") if isinstance(plan.get("product"), dict) else ""
    if not names or not picks or not kind or any(_suggested(p.title, plan) for p in picks) \
            or not all(same_kind(p.title, kinds_in(kind)) for p in picks):
        return names
    out: list[str] = []
    for p in picks:
        name = re.split(r"\s*[,(|/]|\s+-\s+|\s+\d+\s*(?:gb|tb)\b|\s+dual\b|\s+[45]g\b", p.title, maxsplit=1, flags=re.I)[0].strip()
        if name and name.lower() not in {x.lower() for x in out}:
            out.append(name[:60])
    return out[:6]


def _open_budget(plan: dict) -> bool:
    """The request is for a kind of product, not one exact model: other products in the budget are what it asks for."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    return not (str(want.get("model") or "").strip() or (plan.get("model_codes") and not plan.get("need_based")))


def budget_shelf(plan: dict, raw: str, minp, maxp) -> list[Product]:
    """A request with a budget and no exact model ("موبايل كاميرته حلوة في حدود 15 ألف", "تلاجة تحت 20 ألف"): the
    products of our own price pages (/p) of that kind, in the budget, each with its cheapest offer checked on its
    store page in the last few hours (the same price /p shows, with when it was checked). No web search, no model:
    the shopper always gets their real choice in the budget, even when the stores' pages don't open and every model
    is busy (live 2026-12-02: 0 results while /p listed 12+ phones under 15,000)."""
    from . import pages  # (pages imports this module)
    if minp is None and maxp is None:
        return []
    if not _open_budget(plan):
        return []  # one exact model: its own offers, not others in the budget
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = " ".join(filter(None, [str(want.get("kind") or ""), *kinds_in(english_words(_without_budget(raw)))])).lower()
    section = next((c for c, rx in pages._KIND_RE.items() if rx.search(kind)), None)
    if not section:
        return []
    brand = str(want.get("brand") or "").lower().strip()
    if not brand:  # "موبايل سامسونج في حدود 15 ألف" with no model to say so
        brand = next((w for w in english_words(_without_budget(raw)).split() if w in BRANDS), "")
    rows = _db_safe(pages.listed) or []
    rows = pages.distinct([r for r in rows if r.get("category") == section])
    out = []
    for page in rows:
        if brand and brand not in f"{page.get('brand') or ''} {page.get('name') or ''}".lower():
            continue
        listed = pages.fresh_offers(page)
        for o in listed:  # what its page was read to write at its last check: not read again for the comparison
            if plan.get("wants_best") and o.get("specs") and o.get("url") and not _SPECS_KEPT.get(o["url"]):
                _keep_specs(o["url"], o["specs"])
        offers = [o for o in listed if isinstance(o.get("price"), (int, float))
                  and (maxp is None or o["price"] <= maxp) and (minp is None or o["price"] >= minp)]
        if not offers:
            continue
        o = min(offers, key=lambda o: o["price"])
        title = o.get("title") or page.get("name") or ""
        if not same_kind(title, kinds_in(kind)) or not wants_accessory(kind) and is_accessory(title):
            continue  # a page our sorting put in the section but its product is another kind or an accessory
        p = Product(store=o["store"], title=title, price=o["price"], url=o["url"],
                    image=o.get("image") or None, old_price=o.get("old_price"), checked_at=o.get("checked_at"),
                    verified=True, in_stock=True, trusted=True, trust_score=100, trust_signals=["متجر مشهور"])
        p.discount_pct = _discount(p)
        out.append(p)
    out.sort(key=_paid)
    if minp is None and maxp:  # "تحت 15 ألف": things worth the money first, not the cheapest of the kind
        top = [p for p in out if _paid(p) >= WORTH_SHARE * maxp]
        out = top + [p for p in out if p not in top] if len(top) >= 3 else out
    if plan.get("suggested_products"):  # the models the planner picked for this need first
        out = [p for p in out if _suggested(p.title, plan)] + [p for p in out if not _suggested(p.title, plan)]
    out = _varied(out, plan or {"need_based": True}, 1)
    if plan.get("wants_best"):  # "أحسن موبايل من 20 لـ 40": the top of the range is the class they want (the judge
        # still ranks them by what they give), each model at its cheapest first (_varied puts those first)
        seen: set[str] = set()
        firsts = [p for p in out if not ((k := _model_key(p.title, plan)) in seen or seen.add(k))]
        ids = {id(p) for p in firsts}
        firsts.sort(key=lambda p: (not _suggested(p.title, plan), -_paid(p)))
        out = firsts + [p for p in out if id(p) not in ids]
    return out[:SHELF_POOL]


def _is_device_request(plan: dict, raw: str) -> bool:
    """The request is for a phone or a tablet: their names alone tell which one a title is (device_model)."""
    from . import pages  # (pages imports this module)
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = " ".join([str(want.get("kind") or ""), *kinds_in(english_words(_without_budget(raw or "")))]).lower()
    return any(pages._KIND_RE[c].search(kind) for c in ("phones", "tablets")) and not is_accessory(kind)


def _need_fit(plan: dict) -> bool:
    """The request is a need ("موبايل ببطارية كبيرة", "لابتوب للبرمجة"), not only a kind and a budget: a product of
    that kind in the budget isn't a fit by itself, someone who knows the products must say it gives that need."""
    return bool(plan.get("need_based") or plan.get("need_specs"))


def shelf_firsts(shelf: list[Product], plan: dict) -> list[Product]:
    """The shelf's offers shown before any model read them: for a need, only the products the planner picked for it
    (the cheapest phones under 10,000 were a Nokia 105 keypad phone, shown first for "a phone with a big battery" and
    named as the cheapest choice, outside review 2026-12-15); for a kind and a budget, all of them."""
    if not _need_fit(plan):
        return shelf
    if picked := [p for p in shelf if _suggested(p.title, plan)]:
        return picked
    # no pick of the planner's on our pages: the ones worth the money in the budget, never the cheapest of the kind
    maxp = plan.get("max_price")
    return [p for p in shelf if isinstance(maxp, (int, float)) and _paid(p) >= WORTH_SHARE * maxp]


WORTH_SHARE = 0.6  # "تحت 15 ألف": what costs at least this share of the budget is what the shopper has in mind


async def rank_shelf(shelf: list[Product], request: str, need: bool = False,
                     planned: list[Product] | None = None) -> list[Product]:
    """The shelf's SHELF_MAX that best give what the shopper asked for (a model's knowledge of the products), each
    with a line on why; when no model answers in time, the first SHELF_MAX as they are (the planner's picks, then
    by price)."""
    if len(shelf) <= 1 and not need or not llm.available():
        return shelf[:SHELF_MAX] if not need else list(planned or [])[:SHELF_MAX]
    items = "\n".join(f"{i}. {p.title[:110]}" for i, p in enumerate(shelf, 1))
    try:
        got = await llm.ask_json(SHELF_RANK_PROMPT.format(request=request, items=items, n=min(SHELF_MAX, len(shelf))),
                                 timeout=8, prefer="bulk", step="shelf_rank")
    except Exception as e:  # (llm.LLMError, a time-out) the planner's picks, then by price
        log.info("agent: shelf ranking failed: %s", e)
        # (for a need: only the planner's picks, nothing no model said fits it)
        return list(planned or [])[:SHELF_MAX] if need else shelf[:SHELF_MAX]
    order, why = got.get("order") or [], got.get("why") or {}
    picked: list[Product] = []
    for n in order:
        try:
            p = shelf[int(n) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        if p not in picked:
            if isinstance(why.get(str(n)), str) and why[str(n)].strip():
                p.note = shopper_text(why[str(n)].strip()[:140], [])
            picked.append(p)
    if not need:  # (a need: only what the model said gives it, never padded with the cheapest of the kind)
        picked += [p for p in shelf if p not in picked]
    elif not picked:  # (no answer it could use: the planner's picks)
        picked = list(planned or [])
    return picked[:SHELF_MAX]


OVER_STRETCH = 1.3  # nothing in the budget: the nearest offers up to this much over it are shown, marked
OVER_SHOWN = 4
STRETCH_NOTE = ("بس فيه {n} من نفس النوع فوق ميزانيتك بشوية لو تقدر تزوّد، أسعارهم متشيّكة من صفحة المتجر "
                "ومتعلّم عليهم \"أغلى شوية من ميزانيتك\".")


def _over_budget_shelf(plan: dict, raw: str, maxp: float) -> list[Product]:
    """The cheapest few of our checked price pages (budget_shelf) of the kind asked, over the budget by at most
    OVER_STRETCH: alternatives each marked "a bit over your budget" ([] for one exact model or no kind we list)."""
    over = [p for p in shelf_firsts(budget_shelf(plan, raw, None, maxp * OVER_STRETCH), plan) if _paid(p) > maxp]
    over.sort(key=_paid)
    for p in over[:OVER_SHOWN]:
        p.alternative, p.best_deal, p.above_budget = True, False, maxp
    return over[:OVER_SHOWN]


async def _over_budget_found(products: list[Product], plan: dict, raw: str, minp, maxp: float, codes: list[str],
                             web_queries: list[str], vkey: str, options: str) -> list[Product]:
    """The cheapest offers this search found over the budget by at most OVER_STRETCH that the judge says fit and
    whose pages confirm the price, each an alternative marked "a bit over your budget" ([] on any failure)."""
    near = sorted((p for p in _dedupe(products) if maxp < _paid(p) <= maxp * OVER_STRETCH), key=_paid)[:OVER_JUDGED]
    if not near:
        return []
    try:
        review: dict = {}
        _, fits, _, _, _ = await _judge(near, {**plan, "max_price": None, "_second_look": "over"}, raw, minp, None,
                                        codes, web_queries, vkey, info=review)
        if review.get("failed"):  # (no model judged them: a guess by words is no fit over the budget)
            return []
        _label_other_models(fits, raw)
        fits, _, _ = await checked_only(sorted(fits, key=_paid)[:OVER_SHOWN + 2], options, quick=True)
    except Exception as e:  # never costs the answer
        log.info("agent: offers over the budget not judged (%s)", e)
        return []
    # (the judge's alternatives count: over a budget it marks what fits as one, live 2026-12-19, 0 shown)
    out = sorted((p for p in fits if p.verified and p.variant not in SUBTYPE_LABELS), key=_paid)[:OVER_SHOWN]
    for p in out:
        p.alternative, p.best_deal, p.above_budget = True, False, maxp
    return out


OVER_JUDGED = 10  # offers over the budget given to the judge when nothing fits in it


_SHELF_NOTE = re.compile(r"\s*ضفتلك \d+ من صفحات الأسعار.*?إمتى\)\.", re.S)


def _shelf_note_count(summary: str, left: int, minp, maxp) -> str:
    """The summary's price-pages line with the number of those offers still shown (none: the line goes)."""
    return _SHELF_NOTE.sub(lambda _: f" {_shelf_note(left, minp, maxp)}" if left else "", summary or "", count=1).strip()


def _shelf_note(n: int, minp, maxp) -> str:
    where = f" في ميزانيتك ({_budget_text(minp, maxp)})" if minp or maxp else ""
    return (f"ضفتلك {n} من صفحات الأسعار بتاعتنا{where}، وسعر كل واحد اتشيّك من "
            "صفحة المتجر في آخر كام ساعة (مكتوب على كل كارت إمتى).")


def pages_matching(eng: str, minp=None, maxp=None) -> list[Product]:
    """Our price pages (/p) for what the shopper wrote (english_words, no budget), with no model: the section of
    its kind, each page's cheapest offer checked on its store page in the last few hours whose title passes the word
    checks (brand, kind, model, size...). One whose title doesn't say the size asked for comes after the others,
    marked to check the size. For the quick answer when every model is busy: a store's page that doesn't open right
    now (Amazon at night, live 2026-12-10: 4 of 6 Toshiba fridges) still has its price checked a few hours ago,
    which the card says."""
    from . import pages  # (pages imports this module)
    kinds = kinds_in(eng)
    section = next((c for c, rx in pages._KIND_RE.items() if any(rx.search(k) for k in kinds)), None)
    # no kind word ("سامسونج A56 256 جيجا"): a model number the titles must have names the product in any section
    model = any(re.search(r"[a-z]", w) and re.search(r"\d", w) and not re.fullmatch(r"\d+(gb|tb|inch|kg|hp|mah|w|ml)", w)
                for w in eng.split())
    if not section and not model:
        return []
    exact, unsure = [], []
    for page in pages.distinct([r for r in _db_safe(pages.listed) or [] if not section or r.get("category") == section]):
        offers = sorted((o for o in pages.fresh_offers(page) if isinstance(o.get("price"), (int, float))
                         and (maxp is None or o["price"] <= maxp) and (minp is None or o["price"] >= minp)),
                        key=lambda o: o["price"])
        for o in offers:
            title = o.get("title") or page.get("name") or ""
            why = why_not(title, eng)
            if why not in (None, "size?"):
                continue
            p = Product(store=o["store"], title=title, price=o["price"], url=o["url"], image=o.get("image") or None,
                        old_price=o.get("old_price"), checked_at=o.get("checked_at"), verified=True, in_stock=True,
                        trusted=True, trust_score=100, trust_signals=["متجر مشهور"])
            p.discount_pct = _discount(p)
            (exact if why is None else unsure).append(p)
            break
    exact.sort(key=_paid)
    unsure.sort(key=_paid)
    return exact + [_mark_unsure_size(p) for p in unsure]


async def _first_results(stocked: list[Product], plan: dict, raw: str, minp, maxp, codes: list[str],
                         web_queries: list[str], options: str, vkey: str, judged: dict | None = None,
                         handoff: asyncio.Future | None = None) -> dict | None:
    """The big stores' offers from our own price list: judged and checked on their own pages right away, and sent
    to the page as the first results (in ~10-20 s) while the web search for the other stores goes on. None when the
    judge couldn't run (then they're judged with the rest).
    `handoff` gets {"pool", "picks"} as soon as the judge is done (None if it failed): the web offers' judge starts
    then, side by side with this round's page checks, instead of waiting for them too."""
    t = time.monotonic()
    pool, picks, typical = [], [], None
    spare: list[Product] = []
    try:
        info: dict = {}
        pool, picks, _, typical, _ = await _judge(stocked, plan, raw, minp, maxp, codes, web_queries, vkey, info=info,
                                                  budget=FIRST_JUDGE_BUDGET)
        if info.get("failed"):
            _hand(handoff, None)
            return None
        # close alternatives are only offered when no store at all has the product: not before the web is searched.
        # They're kept for the answer (these offers aren't judged again): when the web has no match either, they are
        # the shopper's choices (live 2026-12-10: renewed laptops under 20,000 dropped here, answer 0 results)
        picks = list({id(p): p for p in picks}.values())
        held = [p for p in picks if p.alternative]
        picks = [p for p in picks if not p.alternative]
        _hand(handoff, {"pool": pool, "picks": picks, "alternatives": held})

        def show(done: list[Product]) -> None:  # each offer as soon as its own page confirmed it
            if _preview(done, plan, raw, options, FIRST_NOTE) and judged is not None:
                judged["sent"] = True  # the index-only preview (if still running) must not replace this
        # the full check (not a quick one whose unfinished pages were opened again with the answer, live 2026-12-02:
        # Samsung A56's Amazon and B.TECH offers judged at 18 s, shown only with the answer at 65 s): each offer
        # appears the moment its page confirms it, side by side with the other stores' search
        # (one phone's dearer offers wait for the answer, which opens them only if it needs them: live 2026-12-23,
        # eight Galaxy A56 pages in a 94 s search)
        if not options and _open_budget(plan) and not set_kinds(plan) and _wants_variety(plan) \
                and _is_device_request(plan, raw):
            picks, spare = _spares([], picks, _per_device(plan))
        shown, unchecked, gone = await checked_only(picks, options, on_checked=show) if picks else ([], [], 0)
    except Exception as e:  # the full search still runs
        log.warning("agent: first results failed: %s: %s", type(e).__name__, e)
        if handoff is not None and handoff.done() and handoff.result() is not None:
            # judged already (the web offers' judge counts on that): its picks are checked with the full answer
            return {"pool": pool, "shown": [], "later": picks + spare, "gone": 0, "typical": typical, "unchecked": []}
        _hand(handoff, None)
        return None
    finally:
        _hand(handoff, None)  # (cancelled before the judge answered)
    TIMES["first_results"] = round(time.monotonic() - t, 1)
    log.info("agent: %d first results from our price list in %.1fs", len(shown), time.monotonic() - t)
    if judged is not None:
        judged["sent"] = True  # the index-only preview (if still running) must not replace this
    shown = _keep_budget(shown, minp, maxp)[0]
    if shown:
        _preview(shown, plan, raw, options, FIRST_NOTE, grow=False)
    # an offer its page didn't confirm in the full check isn't checked a second time with the answer (it rarely
    # confirms then, and the shopper waited for it): never shown, like any other
    return {"pool": pool, "shown": shown, "later": spare, "gone": gone, "typical": typical, "unchecked": unchecked}


FIRST_NOTE = "دي أول عروض من المتاجر الكبيرة واتأكدنا من سعرها، ولسه بدور في باقي المتاجر..."
INDEX_NOTE = "دي أول عروض لقيناها في فهرس الأسعار بتاعنا واتأكدنا من سعرها دلوقتي، ولسه بدور في باقي المتاجر..."
MORE_NOTE = "دي العروض اللي اتأكدنا من سعرها لحد دلوقتي، ولسه بتأكد من الباقي..."


def _note_other_sellers(p: Product, html: str) -> None:
    """The page names a lower price of this product from other sellers on it (live 2026-12-02: B.TECH's "Prices
    from other sellers From 8,600 LE" next to an 8,999 buy box): kept for its card, never as this offer's price."""
    try:
        low = extract_mod.other_sellers_from(html)
    except Exception:  # never let it cost the page check
        low = None
    p.other_sellers_from = low if low and low < _paid(p) - 1 and low > _paid(p) * 0.5 else None


def _hand(future: asyncio.Future | None, value) -> None:
    """Gives a waiting step its value once (later calls do nothing)."""
    if future is not None and not future.done():
        future.set_result(value)


def _drop(task: asyncio.Task | None) -> None:
    """A side task whose result is no longer needed: stopped, and its error (if any) read so it isn't logged as lost."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    task.add_done_callback(lambda t: t.cancelled() or t.exception())


MIN_RESULTS = 4  # fewer offers than this after the checks: one more search round in other stores
SEARCH_TARGET = 50  # seconds from the plan to the full answer: the extra round gets what's left of it ...
WIDEN_MIN = 20      # ... but never less than this (with nothing on screen, it's the shopper's only chance)
WIDEN_DEADLINE = 40  # the whole extra round: a shopper with nothing on screen won't wait longer (live: 71 s for 0)
WIDEN_JUDGE_BUDGET = 12  # seconds for judging that round's offers (the first round's are on screen meanwhile)

WIDEN_PROMPT = """A shopper in Egypt asked: {request}
We searched with: {queries}
We found only {n} offer(s) still for sale that fit{option_note}: {found}{stores_note}
Write 2 NEW web searches that would find MORE Egyptian online stores selling what the shopper wants: other wording
(Arabic as Egyptian shops write it, and English), the stores that specialise in this kind of product, other models or
colors of the same product that also fit the request. Never change what the shopper asked for, never repeat the
searches above.
Reply JSON: {{"web_queries": ["...", "..."], "stores": ["2-6 domains of Egyptian stores likely to sell it that we may
have missed"]}}"""


async def more_stores(ctx: dict) -> dict:
    """The shopper tapped "search more stores" under an answer with few offers: the round run() didn't start on its
    own (`ctx` is the `_more` it returned). The new offers go through the same judge and page checks."""
    TIMES.clear()
    names = {f.name for f in fields(Product)}
    found = [Product(**{k: v for k, v in r.items() if k in names}) for r in ctx.get("found") or []]
    plan, options = ctx.get("plan") or {}, ctx.get("options") or ""
    t = time.monotonic()
    picks, unchecked, gone, judged = await _widen(plan, ctx.get("raw") or "", found, set(ctx.get("seen") or []),
                                                  ctx.get("want") or "", options, ctx.get("minp"), ctx.get("maxp"),
                                                  ctx.get("codes") or [])
    TIMES["widen"] = round(time.monotonic() - t, 1)
    _label_other_models(picks, ctx.get("raw") or "")
    picks, _ = _perfume_line_up(picks, ctx.get("raw") or "", plan, found)
    _flag_price_outliers(found + picks, one_product=_one_product(plan, ctx.get("codes")))
    await asyncio.to_thread(_flag_copies, picks, found)
    picks = _ordered(picks, options)
    used = llm.usage()
    alts = sum(p.alternative for p in picks)
    summary = (f"دورت في متاجر تانية ولقيت {count_ar(len(picks) - alts, 'عرض')} زيادة واتأكدت من سعره." if len(picks) > alts
               else "دورت في متاجر تانية ومالقيتش عروض زيادة للموديل ده نقدر نتأكد من سعرها دلوقتي.")
    if alts:
        summary += f" و{count_ar(alts, 'بديل')} قريب (موديل تاني) متعلم عليه إنه بديل."
    if gone:
        summary += f" (شلت {count_ar(gone, 'عرض')} {_found_sold_out(gone)}.)"
    return {"results": [p.to_dict() for p in picks], "count": len(picks), "summary": summary,
            "candidates_checked": judged, "sold_out_dropped": gone, "unchecked": unchecked, "timings": dict(TIMES),
            "llm_usage": {"calls": used["calls"], "tokens": used["tokens"], "by_step": dict(used["by_step"])}}


async def _widen(plan: dict, raw: str, found: list[Product], seen: set[str], want: str, options: str,
                 minp, maxp, codes: list[str]) -> tuple[list[Product], list[dict], int, int]:
    """Too few offers survived the checks: the LLM writes new searches, and the new offers go through the same
    judge and page checks. Returns (new offers, unchecked, dropped as sold out, candidates judged)."""
    _progress("لقيت عروض قليلة، بدور كمان في متاجر تانية...")
    shops = sorted({p.store or trust.domain(p.url) for p in found})
    prompt = WIDEN_PROMPT.format(
        request=plan.get("request") or raw, n=len(found),
        stores_note=(f" All of them are from {' and '.join(shops)}: the shopper wants a choice of stores, so look for "
                     f"OTHER stores (not {' or '.join(shops)})." if 0 < len(shops) <= FEW_STORES else "")
        + (f" None of them is a {' or a '.join(lacking)}, which the shopper wants too: the 2 searches must find "
           f"those (one each), in the same budget." if (lacking := _missing_kinds(found, plan)) else "")
        + (f" All of them are {brand}: the shopper named no brand and wants a choice, so look for products of OTHER "
           f"brands (not {brand}) that fit the same request and budget." if (brand := _one_brand(found, plan)) else ""),
        queries=json.dumps(plan.get("web_queries", []), ensure_ascii=False),
        option_note=f" (with {options} in stock)" if options else "",
        found="; ".join(f"{p.title[:60]} at {p.store}" for p in found) or "none")
    fix = await llm.ask_json(prompt, timeout=10, budget=15, prefer="strong", step="widen")
    queries = [q for q in fix.get("web_queries") or [] if isinstance(q, str) and q.strip()][:2]
    if not queries:
        return [], [], 0, 0
    stores = _domains([d for d in fix.get("stores") or [] if isinstance(d, str)])
    log.info("agent: widening with %s (+%s)", queries, stores)
    products, _ = await _web_find(queries, [], list(dict.fromkeys(stores + _famous_sites(plan))), want=want,
                                  named=_domains(plan.get("shopper_stores")))
    have = {_page_id(p.url) or p.url for p in found}
    products = [p for p in _dedupe(products) if (_page_id(p.url) or p.url) not in seen | have]
    if not products:
        return [], [], 0, 0
    pool, picks, _, _, _ = await _judge(products, plan, raw, minp, maxp, codes, queries,
                                        verdict_key(plan, raw, options), known=found, budget=WIDEN_JUDGE_BUDGET)
    picks = list({id(p): p for p in picks}.values())
    if not picks:
        return [], [], 0, len(pool)
    picks, unchecked, gone = await checked_only(picks, options)
    return picks, unchecked, gone, len(pool)


VERIFY_PICKS = True    # open each result's own page before showing it (tests turn it off unless they check it)
VERIFY_MAX = 25        # results checked per search (the cheapest first); the rest aren't shown
VERIFY_DEADLINE = 9    # opening the result pages ourselves (a well-known store gets KNOWN_PAGE_TIMEOUT)
VERIFY_READER_DEADLINE = 6  # pages we couldn't open, through the reader service
VERIFY_LLM_MAX = 16    # pages without clear product data whose main price the LLM reads, per search
VERIFY_LLM_DEADLINE = 18  # those LLM reads
VERIFY_TOTAL = 18     # the whole check of a search's results (pages, reader, LLM reads), seconds
VERIFY_LLM_MIN = 5     # ... the LLM reads always get at least this
VERIFY_LLM_PARALLEL = 6   # read at once (each on another model)
SHOP_DATA_TRY_TIMEOUT = 4  # a shop's ".js" product data tried before its page, when we don't know if it's Shopify


_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,.")


def _price_moved(html: str, before: float, now: float) -> bool:
    """Take the product page's price over the one we had only when the shopper can see it on the page and can't
    see the old one: a page's data can hold another product's or another option's price (related items, the
    cheapest size), and the price we had may be the right one."""
    if not before / 2 <= now <= before * 2:
        return False
    seen = _shown_numbers(html)
    return now in seen and before not in seen


QUICK_DEADLINE = 5          # the first results (shown by SEARCH_CAP_SECONDS): opening their pages
QUICK_LLM_DEADLINE = 9      # ... and the LLM reading those without clear product data
FIRST_STORE_WAIT = 6       # the big stores' own search, before the first results are judged without it
FIRST_JUDGE_BUDGET = 12     # the judge of the first results (our price list's offers): seconds
PATIENT_DEADLINE = 60      # background checks (today's deals list): nobody waits, so pages get more time
PATIENT_LLM_DEADLINE = 75


async def _shopify_live(client: httpx.AsyncClient, sem: asyncio.Semaphore, todo: list[Product], pages: list,
                        deadline: float) -> list:
    """Shopify product pages: the shop's own live data for the product (price and stock of each option, the same
    address + ".js") takes the place of what was read from the page's words. Its themes keep a hidden "Sold out"
    badge and "back in stock" box in every product page, so reading the text called whole shops sold out (Kimo Store,
    Dream Stores, live 2026-11-28). A page without that data keeps what was read from it."""
    async def live(p: Product, res):
        products, html = res
        url = shopify.product_data_url(p.url)
        if not await asyncio.wait_for(fetchers.robots_allows(client, url), timeout=PAGE_TIMEOUT):
            return res
        async with _host_sem(url), sem:
            r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=PAGE_TIMEOUT)
        got = shopify.parse_product_js(r.text, p.url, p.store) if r.status_code == 200 else []
        if got and extract_mod.foreign_currency(html):  # (the page itself says it's in another money)
            return res
        if got:
            _shop_specs(p.url, p.title, r.text)
        for q in got:
            q.image = next((x.image for x in products if x.image), None) or extract_mod.page_image(html, p.url)
        return (got, html) if got else res
    idx = [i for i, (p, res) in enumerate(zip(todo, pages))
           if not isinstance(res, Exception) and shopify.is_product_page(p.url, res[1])]
    if not idx:
        return pages
    done = await _within(deadline, [live(todo[i], pages[i]) for i in idx])
    out = list(pages)
    for i, res in zip(idx, done):
        if not isinstance(res, Exception):
            out[i] = res
    return out


SELLER_AD_NOTE = "إعلان من بائع على موقع بيع وشراء، مش متجر: كلّمه واتأكد إنه لسه موجود، وعاينه قبل ما تدفع"


def _ad_on_page(p: Product, page: str) -> bool:
    """Marks an offer whose page is one seller's ad (app/ads.py). False when the ad is too old to be shown: its page
    still shows the price, but the item is most likely sold."""
    if not ads.is_ad(page):
        return True
    age = ads.age_days(page)
    if age is not None and age > ads.MAX_DAYS:
        log.info("agent: %s: an ad from %d days ago, not shown", p.store, age)
        p.old_ad = True
        return False
    p.seller_ad, p.best_deal = True, False
    if p.condition is None:
        p.condition = "used" if "UsedCondition" in page or _WANTS_USED.search(_fold(extract_mod._visible_text(page))) else "maybe used"
    if _TRUSTED_SHOPS.search(p.note or ""):  # (the judge's "used, from a trusted store")
        p.note = None
    _add_note(p, SELLER_AD_NOTE)
    return True


async def _verify_stock(picks: list[Product], options: str = "", patient: bool = False,
                        quick: bool = False, use_llm: bool = True, take_moved: bool = False,
                        on_checked=None) -> tuple[list[Product], int]:
    """Before results are shown, open each one's own product page: drop it when the store now says sold out,
    take the page's current price when it changed, and mark it `verified` only when that page, opened just now,
    shows the price we'd show (or its own product data says exactly that price). Anything else - a page we
    can't open, a listing page, a copy kept by a search service - can be old or another option's price.
    `options`: what the shopper must pick on the page (e.g. "مقاس 46"): then the LLM reads every page for that
    option, and an offer whose page doesn't offer it or has it sold out is dropped like a sold-out one.
    Returns (picks still for sale, how many were dropped as sold out or without the shopper's option).
    `on_checked(offers)`: called with the offers confirmed so far each time one more is, so the page can show each
    offer as soon as its own page confirmed it (not when the slowest of them answered)."""
    for p in picks:
        p.verified = False
    todo = sorted((p for p in picks if _page_id(p.url)), key=_paid)[:VERIFY_MAX]
    if not todo:
        return picks, 0
    sold: set[int] = set()
    to_read: list[tuple[Product, str]] = []  # pages the LLM reads for their main product's price
    started = time.monotonic()
    confirmed = [0]

    def confirm() -> None:  # one more offer confirmed on its own page: shown right away (on_checked)
        if on_checked is None:
            return
        done = [q for q in todo if q.verified and id(q) not in sold]
        if len(done) > confirmed[0]:
            confirmed[0] = len(done)
            now = time.time()
            for q in done:
                q.checked_at = now
            try:
                on_checked(done)
            except Exception as e:  # showing it early never costs the check
                log.warning("agent: showing checked offers failed: %s: %s", type(e).__name__, e)

    llm_sem = asyncio.Semaphore(VERIFY_LLM_PARALLEL)
    n_reads = [0]

    def take(p: Product, got: Product | None) -> None:
        if got is None:
            return
        if got.in_stock is False or got.option_ok is False:
            if got.option_ok is False:
                log.info("agent: %s: %s not offered or sold out on its page", p.store, options)
            sold.add(id(p))
            return
        p.option, p.option_ok = got.option, got.option_ok
        if abs(got.price - p.price) >= 1:
            if not p.price / 2 <= got.price <= p.price * 2:  # far off: another item, not this offer
                return
            log.info("agent: %s page price %g (was %g)", p.store, got.price, p.price)
            p.price, p.old_price, p.coupon_price = got.price, None, None
            p.discount_pct = _discount(p)
        p.in_stock = True if got.in_stock is None else got.in_stock
        p.verified = True
        confirm()

    async def read(p: Product, page: str):
        n_reads[0] += 1
        i = n_reads[0]
        async with llm_sem:  # each read starts on another model, so per-minute limits hold
            take(p, await _read_main_price(p.url, page, p.title, spread=i, wanted=options, reuse=True))
    # a size/color to check means every page is read (not only those without product data): more reads, more time
    cap, llm_deadline = (VERIFY_LLM_MAX + 8, VERIFY_LLM_DEADLINE + 8) if options else (VERIFY_LLM_MAX, VERIFY_LLM_DEADLINE)
    if patient:  # every page that needs it is read, with time to spare
        cap, llm_deadline = VERIFY_MAX, PATIENT_LLM_DEADLINE
    elif quick:  # the first results: the shopper is waiting, what isn't read by then comes with the full answer
        llm_deadline = min(llm_deadline, QUICK_LLM_DEADLINE)
    # a page the LLM must read is sent to it as soon as its own check says so, while the next pages are still
    # checked: the reads wait on the models, the checks on the server's CPU (live 2026-12-09, a women's winter
    # jacket in M: 44 Amazon pages checked one by one for 26 s, and the LLM reads that the size needs, which only
    # started after the last check, never ran: 6 offers shown of 59)
    pipeline = use_llm and not patient and llm.available()
    early: list[asyncio.Future] = []
    if (me := asyncio.current_task()) is not None:  # the shopper left: no LLM read keeps running for them
        me.add_done_callback(lambda _: [t.cancel() for t in early])
    async with netguard.guarded_client() as client:
        sem = asyncio.Semaphore(8)
        deadline = PATIENT_DEADLINE if patient else QUICK_DEADLINE if quick else VERIFY_DEADLINE
        retry = []
        # a Shopify shop's own data has bare prices: one that sells in another money isn't checked, so never shown
        hosts = {trust.domain(p.url): p.url for p in todo if shopify.known(p.url) or shopify.maybe(p.url)}
        if hosts:
            moneys = await asyncio.gather(*(_foreign_shop(client, u) for u in hosts.values()))
            foreign = {h for h, cur in zip(hosts, moneys) if cur}
            todo = [p for p in todo if trust.domain(p.url) not in foreign]

        def check_page(p: Product, res) -> None:  # CPU work: in a worker thread, the server keeps answering
            products, html = res
            if not _ad_on_page(p, html):
                return
            _feature_on_page(p, html)
            _specs_on_page(p.url, p.title, html)
            _delivery_on_page(p.url, html)
            coupons.note_page(html, p.url, often=not use_llm)  # a code the store prints on its own page, for /coupons
            pid = _page_id(p.url)
            by_link = [q for q in products if _page_id(q.url) == pid]
            same = by_link or (products if len(products) == 1 else [])
            if not p.image:  # offers read from text (no picture there): the product page's own picture
                p.image = next((q.image for q in same if q.image), None) or extract_mod.page_image(html, p.url)
            if same and options and html.startswith(shopify.LIVE_MARK) \
                    and (pick := _left_to_pick(options, same[0].title)) \
                    and (hit := _option_hit(pick, variants := extract_mod.variant_stock(html))
                         or _only_option(pick, same[0].title, variants or (  # (no choices: the one product)
                             [(same[0].title, same[0].in_stock is not False, same[0].price)] if len(same) == 1 else []))):
                # a Shopify shop's own live data names the shopper's size/color: its stock and price settle it
                _count_read(False)
                _, ok, own = hit
                if not ok:
                    log.info("agent: %s: %s sold out in the shop's data", p.store, options)
                    sold.add(id(p))
                    return
                if own and abs(own - p.price) >= 1:
                    if not MOVED_RANGE[0] <= own / p.price <= MOVED_RANGE[1]:
                        to_read.append((p, html))  # far off: not clearly this offer, the LLM reads the options
                        return
                    log.info("agent: %s %s price %g (was %g)", p.store, options, own, p.price)
                    p.price, p.old_price, p.coupon_price = float(own), None, None
                    p.discount_pct = _discount(p)
                p.in_stock, p.verified, p.option, p.option_ok = True, True, options, True
                return
            if same:
                _count_read(False)
                # the option at our price, when the page's data lists its options; else its cheapest
                q = next((x for x in same if abs(x.price - p.price) < 1 and x.in_stock is not False), None) \
                    or min(same, key=_paid)
                if by_link and (theirs := _colors_named(q.title)) and (ours := _colors_named(p.title)) \
                        and theirs != ours:
                    # the link opens another colour than the card's name says (a listing's links paired with the
                    # wrong names, outside review 2026-12-15: "White" opened the blue headphones): the card shows
                    # what its link opens, at that page's price
                    log.info("agent: %s link is %r, not %r: card follows its page", p.store, q.title, p.title)
                    p.title, p.price, p.old_price, p.coupon_price = q.title, q.price, q.old_price, q.coupon_price
                    p.image = q.image or p.image
                    p.discount_pct = _discount(p)
                if q.in_stock is False:
                    sold.add(id(p))
                    return
                if by_link and abs(q.price - p.price) >= 1 and (html.startswith((shopify.LIVE_MARK, woo.LIVE_MARK))
                                                                 or _price_moved(html, p.price, q.price)):
                    log.info("agent: %s price now %g (was %g)", p.store, q.price, p.price)
                    p.price, p.old_price, p.coupon_price = q.price, q.old_price, q.coupon_price
                    p.discount_pct = _discount(p)
                p.in_stock = True if q.in_stock is None else q.in_stock
                # the page's own data says this price for this product (a single product on the page must
                # also show it: it may be the page's main item or something else)
                p.verified = abs(q.price - p.price) < 1 and (bool(by_link) or shows(_shown_numbers(html), p.price))
                _note_other_sellers(p, html)
                if options and p.verified and q.in_stock is True and _size_option_shown(options, q.title, html):
                    # the shopper's option is a size (256 GB, 55 inch, 10 kg) that this page's own product is: its
                    # name says so and the page has no choices of its own, so its in-stock price is that option's
                    p.option, p.option_ok = options, True
                elif options:  # the page's data is for the product, not the shopper's size/color: the LLM reads it
                    p.verified = False
                if not p.verified:
                    to_read.append((p, html))
                return
            if extract_mod._page_says_sold_out(html, extract_mod._visible_text(html), p.title):
                sold.add(id(p))
                return
            to_read.append((p, html))

        check_lock = asyncio.Lock()  # one page checked at a time (the free server's small CPU), as each one arrives
        # the checks keep to the whole check's time too: each big store page takes the free server 1-3 s, so 20
        # Amazon pages that all arrived in time took 45 s to check one by one (live 2026-12-09, a leather jacket in
        # L: "verify" 44.6 s). A page still waiting when the time is up isn't checked, so its offer isn't shown.
        check_until = started + VERIFY_TOTAL + (8 if options else 0)
        late, checked = [0], [0]

        async def check(p: Product, res) -> None:
            async with check_lock:
                if not patient and time.monotonic() > check_until:
                    late[0] += 1
                    return
                await asyncio.to_thread(check_page, p, res)
                checked[0] += 1
                if pipeline and to_read and to_read[-1][0] is p and id(p) not in sold:
                    _, page = to_read.pop()
                    if not await asyncio.to_thread(_settled_without_llm, p, page, sold, options) \
                            and len(early) < cap:
                        early.append(asyncio.ensure_future(read(p, page)))
            if p.verified:
                confirm()

        checks: dict[int, asyncio.Future] = {}

        async def shop_data(p: Product, trying: bool = False):
            """A Shopify shop's product: its small live data (address + ".js"), not its huge page. None when that
            didn't answer (the page is opened instead). `trying`: a shop not known to run on Shopify yet: a short
            wait, and what it answered is remembered either way."""
            url = shopify.product_data_url(p.url)
            wait = SHOP_DATA_TRY_TIMEOUT if trying else PAGE_TIMEOUT
            try:
                if not await asyncio.wait_for(fetchers.robots_allows(client, url), timeout=PAGE_TIMEOUT):
                    return None
                async with _host_sem(url), sem:
                    r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=wait)
            except Exception as e:
                log.info("agent: %s data: %s", p.store, type(e).__name__)
                return None
            got = shopify.parse_product_js(r.text, p.url, p.store) if r.status_code == 200 else []
            if got:
                _shop_specs(p.url, p.title, r.text)
            if trying:
                (shopify.remember if got else shopify.forget)(p.url)
            return (got, shopify.live_html(r.text)) if got else None

        async def fetch(i: int, p: Product):
            known_shop = shopify.known(p.url)
            if (shopify.known(p.url) and (res := await shop_data(p)) is not None
                    or shopify.maybe(p.url) and (res := await shop_data(p, trying=True)) is not None):
                checks[i] = asyncio.ensure_future(check(p, res))
                if known_shop and not use_llm:  # (our own price pages' checks, never a shopper's search)
                    await _sample_shop_delivery(client, sem, p.url)
                return res
            if woo.known(p.url):  # a WooCommerce shop's product: its own live data (price, stock), not its page
                async with _host_sem(p.url), sem:
                    got = await _woo_read(client, p.url, "product")
                if got:
                    res = (got, woo.LIVE_MARK)
                    checks[i] = asyncio.ensure_future(check(p, res))
                    return res
            res = await (_fetch_page(client, sem, p.url, patient=True) if patient else _fetch_page(client, sem, p.url))
            if shopify.is_product_page(p.url, res[1]):  # checked with its live data below; next time data first
                shopify.remember(p.url)
            else:  # checked as soon as it arrives, outside the pages' deadline: a page that came in time is never lost
                checks[i] = asyncio.ensure_future(check(p, res))
            return res
        pages = await _within(deadline, [fetch(i, p) for i, p in enumerate(todo)],
                              more=None if patient or quick else (KNOWN_PAGES_EXTRA, [trust.is_known(p.url) for p in todo]))
        opened = [sum(1 for res in pages if not isinstance(res, Exception))]
        try:
            pages = await _shopify_live(client, sem, todo, pages, deadline)
        finally:
            if checks:
                await asyncio.gather(*checks.values())
        for i, (p, res) in enumerate(zip(todo, pages)):
            if isinstance(res, Exception):
                retry.append(p)
            elif i not in checks:
                await check(p, res)
        if late[0]:
            log.info("agent: %d result pages arrived but the check's time was up: not shown", late[0])
        if retry:  # the reader service opens the page now (where robots.txt allows): live, not a stored copy
            texts, _ = await fetchers.read_pages(client, [p.url for p in retry],
                                                 deadline=QUICK_DEADLINE if quick else VERIFY_READER_DEADLINE)

            def check_copies() -> None:
                for p in retry:
                    if (text := texts.get(p.url)) is None:
                        continue
                    if extract_mod._page_says_sold_out(text, text, p.title):
                        sold.add(id(p))
                    elif _ad_on_page(p, text):
                        to_read.append((p, text))
            await asyncio.to_thread(check_copies)
    if not use_llm:  # (today's deals list) no LLM call at all: its free daily quota is kept for shoppers' searches
        await asyncio.to_thread(_check_without_llm, to_read, sold, options, take_moved)
        to_read = []
    else:  # a clear page needs no LLM read: only the pages that aren't clear go to the LLM
        to_read = await asyncio.to_thread(
            lambda: [(p, page) for p, page in to_read if not _settled_without_llm(p, page, sold, options)])
    # a number somewhere on the page isn't enough (related items, other sellers, sizes): the LLM reads the price of
    # the page's own product, and only that price is shown
    if (to_read or early) and llm.available():
        deadline = llm_deadline
        if not patient:  # the whole check keeps to VERIFY_TOTAL (live 2026-12-02: up to 27 s, pages + reader + LLM
            # one after the other); a free model that hasn't answered by then rarely does
            deadline = max(VERIFY_LLM_MIN, min(deadline, VERIFY_TOTAL + (8 if options else 0)
                                               - (time.monotonic() - started)))
        # well-known stores first: when time runs out, the offers shoppers trust most are the ones checked
        to_read = sorted(to_read, key=lambda x: (not x[0].trusted, -(x[0].trust_score or 0), _paid(x[0])))
        to_read = to_read[:max(0, cap - len(early))]
        # each read is taken as soon as it answers (and its offer shown, with on_checked); a read still running at
        # the deadline gives nothing
        await _within(deadline, early + [read(p, page) for p, page in to_read])
    else:
        for task in early:
            task.cancel()
    if (rounds := _VERIFY_ROUNDS.get()) is not None and len(rounds) < 12:
        rounds.append({"pages": len(todo), "opened": opened[0], "checked": checked[0], "late": late[0],
                       "reader": len(retry), "llm_reads": n_reads[0], "confirmed": sum(1 for p in todo if p.verified),
                       "dropped": len(sold), "seconds": round(time.monotonic() - started, 1)})
    for p in todo:
        if not p.verified and id(p) not in sold:
            log.info("agent: %s: no confirmed price on its page, not shown", p.store)
    if sold:
        log.info("agent: %d results sold out on their own page: %s", len(sold),
                 [p.store for p in picks if id(p) in sold])
        _note_gone(p for p in picks if id(p) in sold)
    return [p for p in picks if id(p) not in sold], len(sold)


def _check_without_llm(to_read: list[tuple[Product, str]], sold: set[int], options: str,
                       take_moved: bool = False) -> None:
    """Today's deals list and the product pages: every page is checked with no LLM call (see _settled_without_llm).
    The price was read from the store's own list page a few hours ago, so the page showing that exact number anywhere
    is enough. `take_moved`: (product pages) when the store's learned reader or buy box reads another price for the
    page's own product, that price is shown instead (a deal is dropped instead: its discount was the old price's)."""
    for p, page in to_read:
        _settled_without_llm(p, page, sold, options, near_title=False, take_moved=take_moved)


MOVED_RANGE = (0.5, 2.0)  # a page's own new price this far from the listing's is likely another item: not taken


def _take_moved(p: Product, price: float, old_price: float | None = None) -> bool:
    """The page's own reader says a new price for this product: it's shown instead of the listing's old one."""
    if not p.price or not MOVED_RANGE[0] <= price / p.price <= MOVED_RANGE[1]:
        return False
    log.info("agent: %s price now %g (was %g)", p.store, price, p.price)
    p.price, p.coupon_price = float(price), None
    p.old_price = old_price if old_price and old_price > price else None
    p.discount_pct = _discount(p)
    return True


def _settled_without_llm(p: Product, page: str, sold: set[int], options: str, near_title: bool = True,
                         take_moved: bool = False) -> bool:
    """A page without product data for the offer, checked with no LLM call: the store's learned recipe
    (app/recipes.py) reads the main product's price and stock; without one, the page must show exactly the price we'd
    show. `near_title`: (a search, where a price can come from anywhere) that number must sit right where the page
    names the product, before the related items lower down. True when the page settled it (checked or sold out);
    False leaves it to the LLM (a size/color to check, reader text, or a page that isn't clear)."""
    if "<" not in page[:2000] or (options and not _size_option_shown(options, p.title, page)):
        return False
    if got := recipes.read(p.url, page):
        price, stock = got
        _count_read(False)
        if stock is False:
            sold.add(id(p))
            return True
        if shows(_shown_numbers(page), price) and (abs(price - p.price) < 1 or take_moved and _take_moved(p, price)):
            p.verified, p.in_stock = True, True
            if options:
                p.option, p.option_ok = options, True
            return True
        return False
    if got := _by_buybox(p.url, page, p.title):
        _count_read(False)
        if got.in_stock is False:
            sold.add(id(p))
            return True
        if abs(got.price - p.price) < 1 or take_moved and _take_moved(p, got.price, got.old_price):
            p.verified, p.in_stock = True, True
            if options:
                p.option, p.option_ok = options, True
            return True
        return False  # its price moved: the next step reads it (and takes the page's price)
    if near_title:
        words = [w for w in re.split(r"\W+", p.title) if len(w) > 2]
        top = _page_text(page, words, NEAR_TITLE_CHARS, base_url=p.url, top=True)
        named = sum(w.lower() in top.lower() for w in words)
        if (not words or named < max(2, len(words) * 0.6) or not shows(_shown_numbers(top), p.price)) \
                and not shows(_shown_numbers(_near_heading(page, p.url)), p.price) \
                and not any(shows(_shown_numbers(spot), p.price) for spot in _after_own_name(page, p.url)):
            return False
    elif not shows(_shown_numbers(page), p.price):
        return False
    _count_read(False)
    p.verified, p.in_stock = True, True
    if options:
        p.option, p.option_ok = options, True
    return True


HEADING_BEFORE = 400  # text right before a page's own heading that still belongs to its product (a "new from"
#                      offers box, the gallery); breadcrumbs and menus come before that


def _near_heading(page: str, url: str) -> str:
    """The page's text where it names its own product: from a little before its one heading (<h1>) to NEAR_TITLE_CHARS
    after it. The page opened is the offer's own page, so its heading names the offer's product whatever language or
    wording our listing used (an Amazon page in Arabic for an English listing title): a price shown here is the
    product's, before the related items lower down. "" when the page has no such heading."""
    try:
        got = buybox._heading(HTMLParser(page))
    except Exception:
        return ""
    if not got:
        return ""
    name = got[1]
    # the heading itself, not the same name in the breadcrumbs or the menu above it: a mark is put right before it
    for m in re.finditer(r"<h1\b[^>]*>(.*?)</h1\s*>", page, flags=re.S | re.I):
        if " ".join(unescape(strip_tags(m.group(1))).split()) == name:
            text = _page_text(page[:m.start()] + f" {_HEADING_MARK} " + page[m.start():], [], 10 ** 7, base_url=url)
            at = text.find(_HEADING_MARK)
            if at >= 0:
                text = text.replace(_HEADING_MARK, " ")
                return text[max(0, at - HEADING_BEFORE):at + len(name) + NEAR_TITLE_CHARS]
    return ""


_HEADING_MARK = "\u2063heading\u2063"
NAMED_PRICE_CHARS = 160  # a price written right after the page's own full product name ("This item: <name> EGP 825")


def _after_own_name(page: str, url: str) -> list[str]:
    """The short texts right after each place the page writes its product's whole name (its heading) again, lower
    down: a "bought together" box's "this item: <name> <price>", a sticky buy bar. A price there is the product's own:
    another product never carries this product's whole name."""
    try:
        got = buybox._heading(HTMLParser(page))
    except Exception:
        return []
    if not got or len(got[1]) < 25:  # (a short name could be part of another product's)
        return []
    name = got[1]
    text = _page_text(page, [], 10 ** 7, base_url=url)
    out, at = [], text.find(name)
    while at >= 0 and len(out) < 6:
        out.append(text[at + len(name):at + len(name) + NAMED_PRICE_CHARS])
        at = text.find(name, at + len(name))
    return out


def _size_option_shown(options: str, title: str, page: str) -> bool:
    """The options the shopper must pick are all sizes ("256 جيجا", "55 بوصة", "10 كيلو"), the product's own name
    shows each of them, and the page offers no choices of its own (sizes or colors with their own stock or price):
    the page sells exactly that size, no LLM read needed. Another option ("4K", a color) counts the same way when
    both the product's name and the page's own name say it. A page with choices still goes to the LLM, which reads
    the page for that option."""
    sizes, features = [], []
    for part in options.split("،"):
        eng = english_words(part)
        got = wanted_sizes(eng)
        if got and eng.strip() == " ".join(f"{n} {u}" for n, u in got):
            sizes += got
        elif words := [_color_en(w) for w in ((eng.split() + [w for w in normalize(part).split() if _color_en(w) != w])
                                              or normalize(part).split()) if w.lower() not in _OPTION_WORDS]:
            features.append(words)  # not a size ("4K", "Black", "اسود"): its words must name the product
        else:
            return False
    if not all(shows_size(title, n, u) for n, u in sizes):
        return False
    if any(re.search(r"\w", label) for label, _, _ in extract_mod.variant_stock(page)):
        return False  # (an option with no name, "…", is a placeholder, not a choice)
    # the page's name for its product shows the size too (not only our listing's title)
    h1 = first_block(page, "h1")
    name = " ".join(unescape(strip_tags(h1.group(1))).split()) if h1 else ""
    if not name or not all(shows_size(name, n, u) for n, u in sizes):
        return False
    for words in features:  # "4K", a color: the page's own name says it (our listing's title may be cut short)
        have = set(re.split(r"\W+", english_words(name).lower())) | set(re.split(r"\W+", _fold(normalize(name))))
        have |= {_color_en(w) for w in have}  # (an Arabic name's color: "اسود" is "black")
        # a word or its longer form ("cool" -> "cooling", "heat" -> "heating")
        if not all(_fold(w) in have or len(w) >= 4 and any(h.startswith(_fold(w)) for h in have) for w in words):
            return False
    # where the page shows its product (name, price, choices), another size of the same kind its name doesn't have
    # ("128GB | 256GB" buttons) means the shopper picks the size there: the LLM reads that
    top = normalize(_page_text(page, name.split(), NEAR_TITLE_CHARS, base_url="", top=True))
    top = re.sub(r"\[link: [^\]]*\]", " ", top)  # (a link's address: "...-1-5-hp-..." is not a "5 hp" button)
    named = normalize(name)
    for _, unit in sizes:
        ar = AR_UNITS.get(unit, unit)
        for m in re.finditer(rf"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:-\s*)?(?:{unit}|{ar})", top):
            if not shows_size(named, m.group(1), unit):
                return False
    return True


def shows(shown: set[float], price: float) -> bool:
    """The page shows this price: the same number, or its pounds part (stores often write the piasters apart,
    small and raised: "EGP2,413" then "43", so the page text holds 2413 and 43, not 2413.43)."""
    return price in shown or int(price) in shown


_SHOWN_KEPT: "OrderedDict[tuple[int, int], frozenset[float]]" = OrderedDict()  # (by the page's hash: no page kept)
_SHOWN_KEPT_MAX = 48
_SHOWN_LOCK = threading.Lock()


def _shown_numbers(page: str) -> frozenset[float]:
    """The numbers a shopper sees on the page. One store page is asked this by several steps of the same search (the
    first results' check, the web round, the final check, the price-moved test...) and each took 0.1-0.25 s of
    the free server's CPU for an Amazon page: worked out once per page text (the last few kept)."""
    key = (len(page), hash(page))
    with _SHOWN_LOCK:
        got = _SHOWN_KEPT.get(key)
        if got is not None:
            _SHOWN_KEPT.move_to_end(key)
            return got
    got = frozenset(extract_mod._visible_numbers(cards_mod.latin_digits(page)))
    with _SHOWN_LOCK:
        _SHOWN_KEPT[key] = got
        while len(_SHOWN_KEPT) > _SHOWN_KEPT_MAX:
            _SHOWN_KEPT.popitem(last=False)
    return got


async def checked_only(picks: list[Product], options: str = "", patient: bool = False,
                       quick: bool = False, use_llm: bool = True,
                       take_moved: bool = False, on_checked=None) -> tuple[list[Product], list[dict], int]:
    """What may be shown with a price: only offers whose own page, opened just now, shows that price (and, when the
    shopper named a size/color..., offers that option). Returns (those offers, the others (never shown to the
    shopper), how many were sold out or without that option). `take_moved`: see _check_without_llm.
    `on_checked`: see _verify_stock (each confirmed offer as soon as its page confirmed it)."""
    if not (picks and VERIFY_PICKS):
        return picks, [], 0
    picks, gone = await _verify_stock(picks, options, patient, quick, use_llm, take_moved, on_checked)
    for p in picks:
        _option_settled(p, options)
    unchecked = [{"store": p.store, "title": p.title, "url": p.url, **({"old_ad": True} if p.old_ad else {})}
                 for p in picks if not p.verified]
    now = time.time()
    for p in picks:
        if p.verified:
            p.checked_at = now
    return [p for p in picks if p.verified], unchecked, gone


# A product link the shopper pasted into the chat ("it's on this page but your search didn't list it", live
# 2026-12-19: an Etisalat link for the Infinix NOTE 60 Pro, answered from the model's memory, "their price there is
# great", with the page never opened)
_LINK = re.compile(r"https?://[^\s<>\"'«»]+", re.I)
_LINK_TAIL = ".,،؛;:!?؟)]}'\""


def _own_site(url: str) -> bool:
    host = trust.domain(url)
    own = trust.domain(os.getenv("SITE_URL", "") or "")
    return bool(host) and (host == own or host.endswith((".onrender.com", "catchna.com")))


def shop_link(text: str) -> str:
    """The first link in the shopper's message to a store page in their market (not our own site, a search engine,
    an article...), else ""."""
    for m in _LINK.finditer(text or ""):
        url = m.group(0).rstrip(_LINK_TAIL)
        if not _own_site(url) and trust.is_shop_candidate(url) and urlparse(url).path.strip("/"):
            return url
    return ""


LINK_PAGE_TIMEOUT = 20.0  # the shopper waits for this one page only
_LISTING_PARTS = {"s", "search", "browse", "catalogsearch", "category", "categories", "collections", "brand",
                  "brands", "deals"}
_PRODUCT_PARTS = {"dp", "gp", "product", "products", "p", "item", "items"}


def listing_link(url: str) -> bool:
    """A link to a page of many products (a store's search, a category, a brand or deals portal) and not to one
    product: no item number in it, a search/category/brand part, no product part (live 2026-12-22: an Amazon
    ".../tez/browse/search?qcbrand=..." portal, "give me all products with 25% off", answered "page didn't open")."""
    parts = {s for s in unquote(urlparse(url).path).lower().split("/") if s}
    return bool(parts & _LISTING_PARTS) and not parts & _PRODUCT_PARTS and not _item_ids(url)


async def check_link(url: str, options: str = "") -> tuple[Product | None, str]:
    """Opens the page the shopper sent and reads its own product's price the way a search checks an offer: from the
    page's product data, the store's learned reader or buy box, or an LLM read of the page just opened. Returns (the
    offer, verified, with that price) or (None, why: "refused" / "open" / "sold_out" / "option" / "no_price" / "listing": a page of many products).
    Only public internet addresses are opened, every redirect checked too (app/netguard.py): a pasted link that
    points at, or redirects to, this server or a private network is answered as a page that didn't open."""
    if listing_link(url):
        return None, "listing"
    if not await netguard.allowed(url):
        log.warning("agent: the shopper's link is not a public address: not opened")
        return None, "open"
    try:
        async with netguard.guarded_client() as client:
            products, html = await _open_page(client, asyncio.Semaphore(1), url, timeout=LINK_PAGE_TIMEOUT,
                                              even_slow=True)
    except (RobotsDisallowed, RobotCheck):
        return None, "refused"
    except Exception as e:  # (timeout, 4xx/5xx, a bad address)
        log.info("agent: the shopper's link didn't open: %s", type(e).__name__)
        return None, "open"
    pid = _page_id(url)
    same = [q for q in products if pid and _page_id(q.url) == pid] or (products if len(products) == 1 else [])
    title = (same[0].title if same else "") or extract_mod.page_title(html) or url
    if same and (seed := min(same, key=_paid)).price > 0:
        if seed.in_stock is False:
            return None, "sold_out"
        seed = _replace(seed, url=url, store=trust.store_name(url), trusted=trust.is_known(url))
        shown, _, gone = await checked_only([seed], options, patient=True)
        if shown and shown[0].verified:
            return shown[0], ""
        if gone:
            return None, "option" if options else "sold_out"
    try:
        got = await _read_main_price(url, html, title, wanted=options)
    except Exception as e:  # (every model busy)
        log.info("agent: reading the shopper's link failed: %s", type(e).__name__)
        got = None
    if got is not None and got.in_stock is False:
        return None, "sold_out"
    if got is not None and options and got.option_ok is False:
        return None, "option"
    if got is None or not got.price:
        return None, "no_price"
    got = _replace(got, title=got.title if got.title and got.title != url else title, url=url, verified=True,
                   in_stock=True if got.in_stock is None else got.in_stock, checked_at=time.time(),
                   image=got.image or (same[0].image if same else None) or extract_mod.page_image(html, url))
    return got, ""


_CHECK_WORDS = re.compile(r"تأكد|اتأكد|متأكد|تاكد|اتاكد|متاكد|check|confirm", re.I)
PICK_OPTION_NOTE = "صفحته فيها {option} متاح، اختاره من الصفحة قبل الشراء"
_OPTION_NOTE_WORDS = re.compile(r"مقاس|المقاس|size|لون|اللون|colou?r|سعة|المساحة|storage", re.I)


def _option_settled(p: Product, options: str) -> None:
    """The judge, seeing only the title, wrote "مقاس مش متأكد، تأكد من المقاس" and kept it unsure; the page then
    confirmed the size: the card's note and the answer must not still say to check it (launch audit 2026-12-18:
    "مقاس 43 confirmed" cards whose note said the size wasn't sure). The note's clauses about checking the option go;
    when nothing else was left to check, the offer is sure."""
    if not (options and p.option_ok is True and p.note):
        return
    opt = {w for w in re.findall(r"\w+", options.lower()) if len(w) > 1}
    clauses = [c.strip() for c in re.split(r"[،,;؛.]|\s-\s", p.note) if c.strip()]

    def about_option(c: str) -> bool:
        return bool(_CHECK_WORDS.search(c)) and (bool(_OPTION_NOTE_WORDS.search(c))
                                                 or bool(opt & set(re.findall(r"\w+", c.lower()))))
    def other_size(c: str) -> bool:  # "المقاس المذكور 44" while the page offers the 43 asked (live 2026-12-19: an
        # Amazon listing of one size whose page lets the shopper pick the others)
        nums = set(re.findall(r"\d+(?:\.\d+)?", cards_mod.latin_digits(c)))
        return bool(_OPTION_NOTE_WORDS.search(c)) and bool(nums) and not nums & opt
    kept = [c for c in clauses if not about_option(c) and not other_size(c)]
    if len(kept) == len(clauses):
        return
    if any(other_size(c) for c in clauses):
        kept.append(PICK_OPTION_NOTE.format(option=options))
    p.note = "، ".join(kept) or None
    if p.unconfirmed and not any(_CHECK_WORDS.search(c) for c in kept):
        p.unconfirmed = False


_STORE_WORDS = {name: host for host, name in coupons.STORE_NAMES.items()} | {
    "امازون": "amazon.eg", "جوميا": "jumia.com.eg", "نون": "noon.com"}


def _names_unshown(sentence: str, picks: list[Product]) -> bool:
    """The sentence names a store, or a Latin-script product name, that no card under it carries (live 2026-12-14:
    "the best choice is the Miza jacket on Amazon" over one Jumia card: the judge's pick that the page checks dropped)."""
    shown = " ".join(f"{p.title} {p.store} {urlparse(p.url).netloc}" for p in picks)
    folded = f" {_fold(shown)} "
    for word, host in _STORE_WORDS.items():
        if re.search(rf"(?<![\u0600-\u06ff]){re.escape(word)}(?![\u0600-\u06ff])", sentence) and \
                not any(host.split(".")[0] in _fold(f"{p.store} {p.url}") for p in picks):
            return True
    return any(f" {w} " not in folded and w not in folded
               for w in re.findall(r"[a-z][a-z0-9]{2,}", _fold(re.sub(r"[\u0600-\u06ff]+", " ", sentence))))


ALTS_BELOW = "وتحت النتايج دي فيه بدائل قريبة"


_CARD_LINES = re.compile(r"بدائل|بديل|ضفتلك|أرخصها|ارخصها|أرخص سعر|ارخص سعر|مكتوب على كل|متعلم علي|تحت النتايج")


def _without_card_lines(summary: str) -> str:
    """The summary's sentences that don't speak of cards on screen (for an answer left with none)."""
    parts = re.split(r"(?<=[.!؟?])\s+", summary or "")
    return " ".join(x for x in parts if x and not _CARD_LINES.search(x)).strip()


_NOTHING_FITS = re.compile(r"مفيش\s+(?:اي\s+|أي\s+)?(?:عروض|عرض|نتايج|نتائج|حاجه|حاجة|منتجات|موبايلات|تطابق)|"
                           r"مالقيتش|ما\s*لقيتش|مالقيناش|ما\s*لقيناش|لم\s+(?:اجد|أجد|نجد)|لا\s+توجد|"
                           r"no\s+(?:matching\s+)?(?:offers?|results?|matches)|nothing\s+(?:fits|matches)", re.I)


_COPY_WORDS = re.compile(r"تقليد|مقلد|كوبي|(?:مش|غير)\s+(?:ال)?[أا]صلي|\b(?:copy|copies|fakes?|replicas?|counterfeit)\b", re.I)
_TRUSTED_SHOPS = re.compile(r"(?:متاجر|متجر|محلات|أماكن|اماكن|مواقع|بائعين)\s+(?:\S+\s+)?(?:موثوق|مضمون|معروف|مشهور)|"
                            r"trusted\s+(?:stores?|shops?|sellers?)", re.I)
RANKED_LEAD = "رتبتهم من الأنسب ليك للأقل، وأولهم"


def _short_name(title: str) -> str:
    """A card's name short enough for a sentence: up to its first separator, at most 8 words."""
    name = re.split(r"\s+[-–|،,(]\s*|\s*[|(]", title or "")[0].strip()
    name = re.sub(r"(?:\s+(?:with|and|for|from|by|of|مع|من|في|على|و))+$", "", " ".join(name.split()[:8]), flags=re.I)  # "... X8 Pro 5G with (gift)"
    return name or (title or "")[:60]


_OWN_LEADS = ("مفيش تطابق مؤكد", "لسه بنراجع باقي المتاجر", "مالقيناش جديد بالشروط دي")


def _honest_summary(summary: str, picks: list[Product], pending: bool = False) -> str:
    """The judge's summary names prices from before the page check; they may now be wrong or not shown at all.
    Keep only its sentences without numbers, and state the cheapest checked price ourselves. With no exact match
    the answer says so first, and the alternatives are named as alternatives."""
    sentences = [x for x in re.split(r"(?<=[.!؟?])\s+", summary or "") if x and not _NUMBER.search(x)
                 and not x.startswith(ALTS_BELOW) and not x.startswith(_OWN_LEADS)]  # (our own lines, made again
    # below: a saved answer said "مفيش تطابق مؤكد للموديل ده..." twice, live 2026-12-23 "Infinix Note 60 ultra")
    if picks:  # a brand the list doesn't have: "JBL و Joyroom" promised over four Ankers (live 2026-12-02)
        have = set().union(*(_brands_in(p.title) for p in picks))
        sentences = [x for x in sentences if _brands_in(x) <= have and not _names_unshown(x, picks)]
    if picks and not any(p.suspect or _COPY_WORDS.search(p.note or "") for p in picks):
        # a warning about copies the judge left out, over cards with none (live 2026-12-28: "avoid offers labeled
        # 'copy/fake'" over 11 offers of known stores)
        sentences = [x for x in sentences if not _COPY_WORDS.search(x)]
    if any(p.seller_ad for p in picks):  # a private seller's ad is no "trusted store"
        sentences = [x for x in sentences if not _TRUSTED_SHOPS.search(x)]
    exact = [p for p in picks if not p.alternative]
    if exact:  # offers that fit are on screen: a judge's "nothing fits" about one batch never stays (live 2026-12-19:
        # "للأسف مفيش عروض مطابقة" over 11 phones in the budget)
        sentences = [x for x in sentences if not _NOTHING_FITS.search(x)]
    keep = without_counts(" ".join(sentences))
    if not picks:
        return keep
    what = ("للسعة اللي طلبتها" if any(p.other_size for p in picks) else "للموديل ده"
            if any(p.other_model for p in picks) else "للي طلبته بالظبط")
    if not exact and pending:  # a preview while the search goes on: no verdict yet (live 2026-12-07: "0 تطابق" at
        # 4 offers, then 10 matches in the answer)
        best = min(picks, key=_paid)
        looked = {"للسعة اللي طلبتها": "السعة اللي طلبتها", "للموديل ده": "الموديل ده"}.get(what, "اللي طلبته بالظبط")
        return (f"لسه بنراجع باقي المتاجر وبندوّر على {looked}. لحد دلوقتي دي أقرب "
                f"بدائل لقيناها ومتعلم على كل واحدة إنها بديل، أرخصها {text_ar(_paid(best), sign=None)} في {best.store}. {keep}").strip()
    if not exact and any(_old_or_used(p) for p in picks) and not all(_old_or_used(p) for p in picks):
        # used ones with the specs asked and new ones below them (live 2026-12-19: a new Asus at 19,999 among used
        # Latitudes under "مفيش تطابق مؤكد"): what the cards are, said plainly
        best = min(picks, key=_paid)
        return (f"مالقيناش جديد بالشروط دي كلها في المتاجر اللي دورنا فيها، فدي أقرب اختيارات: مستعمل أو متجدد "
                f"(مكتوب على كل واحد حالته) وجديد بمواصفات أقل، أرخصها {text_ar(_paid(best), sign=None)} في {best.store}. {keep}"
                ).strip()
    if not exact and all(_old_or_used(p) for p in picks):
        # used ones in the budget ARE the answer when no new one is sold at that price: said plainly, not "no match"
        best = min(picks, key=_paid)
        return (f"مالقيناش جديد بالشروط دي في المتاجر اللي دورنا فيها، فدي أجهزة مستعملة أو متجددة ومكتوب على كل واحدة "
                f"حالتها، أرخصها {text_ar(_paid(best), sign=None)} في {best.store}. {keep}").strip()
    if not exact:
        best = min(picks, key=_paid)
        return (f"مفيش تطابق مؤكد {what} في المتاجر اللي دورنا فيها. دي أقرب بدائل ليه ومتعلم على كل واحدة إنها بديل، "
                f"أرخصها {text_ar(_paid(best), sign=None)} في {best.store}. {keep}").strip()
    # a narrower kind comes after the plain ones, so the line never names it over them (live 2027-01-02: a coffee whisk
    # named first over 24 blenders)
    plain = [p for p in exact if p.variant not in NARROWER_LABELS] or exact
    sure = [p for p in plain if not _unsure(p)]
    ranked = [p for p in sure or plain if p.fit_rank is not None and not _doubtful(p)]
    if ranked:  # the list is best fit first (a need, a gift, "أحسن موبايل"): the line names the first card, never the
        # cheapest one further down (live 2026-12-23: "cheapest 17,777" over a Galaxy A17 first for the best phone)
        best = min(ranked, key=lambda p: (_size_unsure(p), bool(p.unconfirmed), p.fit_rank, _paid(p)))
        lead = (f"{RANKED_LEAD} {_short_name(best.title)} بـ {text_ar(_paid(best), sign=None)} في {best.store}، "
                f"بسعر اتأكدنا منه من صفحة المتجر.")  # (not "now": some come from our price pages, checked hours ago)
    else:
        best = min(sure or [p for p in plain if not _doubtful(p)] or plain, key=_paid)
        lead = f"أرخص سعر اتأكدنا منه من صفحة المتجر دلوقتي: {text_ar(_paid(best), sign=None)} في {best.store}."
    if not sure:  # (the first card itself says what's still to check: the line says it too)
        lead = lead[:-1] + f"، بس لسه اتأكد من {_unsure(best)} على صفحته."
    if len(exact) < len(picks):
        alts = [p for p in picks if p.alternative]
        which = ("نفس الموديل بسعة تانية" if all(p.other_size for p in alts) else "سعة تانية أو موديلات تانية"
                 if any(p.other_size for p in alts) else "موديلات تانية")
        lead += f" {ALTS_BELOW} ({which}) متعلم عليها إنها بدائل."
    return f"{lead} {keep}".strip()


# the cheapest-price line _honest_summary opens a summary with: made again from the cards actually sent
_LEAD = re.compile(r"^(?:(?:مفيش تطابق مؤكد|لسه بنراجع باقي المتاجر|مالقيناش جديد بالشروط دي) .+?أرخصها [\d,]+(?: جنيه و\d+ قرش)? في .+?\.(?=\s|$)"
                   r"|(?:أرخص سعر اتأكدنا منه من صفحة المتجر دلوقتي: [\d,]+(?: جنيه و\d+ قرش)? في .+?"
                   r"|رتبتهم من الأنسب ليك للأقل، وأولهم .+? بـ [\d,]+(?: جنيه و\d+ قرش)? في .+?، (?:بسعر اتأكدنا منه من صفحة المتجر|وكل الأسعار اتأكدنا منها من صفحة المتجر دلوقتي)"
                   r")(?:، بس لسه اتأكد من .+? على صفحته)?\.(?=\s|$)"
                   r"(?: وتحت النتايج دي فيه بدائل قريبة \([^)]*\) متعلم عليها إنها بدائل\.)?)\s*")
# a sentence saying it found or picked something: with no card under it, a promise the answer doesn't keep
_FOUND_CLAIM = re.compile(r"(?<!ما)(?<!م)لقي(?:نا|ت|تلك|نالك|تهولك)(?!ش)|رشحت|اخترت|اخترنا|ترشيح|أحسن عرض|احسن عرض|"
                          r"أفضل عرض|افضل عرض|هتلاقي|ننصحك ب|أنصحك ب|انصحك ب")
_OUR_LINES = ("معرفش مكانك", "مالقيناش", "مقدرناش نتأكد", "مفيش", "اتأكدنا", "اتشيّك", "ميزانيتك", "ضفتلك", "شلت", "دورت")  # our own fixed lines: never dropped here


def claims_found(text: str) -> bool:
    """The text says it found or picked products for the shopper ("لقيتلك كذا موديل")."""
    return bool(_FOUND_CLAIM.search(text or ""))


def _card_prices(r: dict) -> set[int]:
    return {round(float(r[k])) for k in ("price", "old_price", "coupon_price", "other_sellers_from", "above_budget")
            if isinstance(r.get(k), (int, float))}


def _note_matches(note: str, known: set[int]) -> str:
    """A card's note without the parts naming a price the card doesn't show (live 2026-12-06: "سعر 1227" on a card
    of 1,499: the judge read the list price before the page check)."""
    parts = re.split(r"(?<=[.!؟?،,؛:])\s+|\s+(?=و(?:كمان|سعره|سعرها|بسعر)\b)", note or "")
    keep = [x for x in parts if not any(n >= 50 and not any(abs(n - k) <= 1 for k in known)
                                        for n in _money_amounts(x))]
    return " ".join(keep).strip(" ،,؛:")


def _says_only(text: str, brands: set[str], empty: bool) -> str:
    """The text's sentences that name no brand the cards (or the shopper) don't have, and, with no card at all, that
    don't say something was found (live 2026-12-06: "لقينا لك لابتوب Asus Vivobook" over "0 مناسب")."""
    out = []
    for x in re.split(r"(?<=[.!؟?\n])\s+", text or ""):
        if not x.strip():
            continue
        ours = any(w in x for w in _OUR_LINES)
        if not ours and not _brands_in(x) <= brands:
            continue
        if empty and not ours and _FOUND_CLAIM.search(x):
            continue
        out.append(x)
    return " ".join(out).strip()


# a spec the answer's words give (a battery, a camera, a screen's size or rate, a power): the number and its unit,
# however written ("7000 mAh", "7000mAh", "7000 مللي أمبير", "6.7 بوصة")
_SPEC_UNITS = {"mah": r"m\s?ah|مل+ي\s?(?:ا|أ)مبير|ملل?ي?\s?امبير", "mp": r"mp|megapixels?|ميجا\s?بكسل|ميجابكسل",
               "hz": r"hz|هرتز", "inch": r"inch(?:es)?|in\b|\"|بوصة|انش|إنش", "w": r"w(?:att)?s?\b|وات"}
_SPEC = re.compile(r"(?<![\d.])(\d{1,2}(?:[.,]\d)?|\d{2,5})\s?(?:" + "|".join(f"(?P<{u}>{rx})" for u, rx in _SPEC_UNITS.items())
                   + r")(?![a-z])", re.I)


def _specs(text: str) -> dict[str, set[float]]:
    """The specs a text gives: unit -> the numbers it says for it."""
    out: dict[str, set[float]] = {}
    for m in _SPEC.finditer(cards_mod.latin_digits(text or "")):
        unit = next(u for u in _SPEC_UNITS if m.group(u))
        out.setdefault(unit, set()).add(float(m.group(1).replace(",", ".")))
    return out


def _specs_differ(said: str, card_titles: list[str]) -> bool:
    """The text gives a spec that the cards' own names (the store's page) give otherwise for the same unit: its
    battery "7000 mAh" where every card of it says "5000mAh". Nothing differs when no card says that unit."""
    ours = _specs(said)
    if not ours or not card_titles:
        return False
    for unit, values in ours.items():
        theirs = set().union(*(_specs(t).get(unit, set()) for t in card_titles))
        if theirs and not values & theirs:
            return True
    return False


def _model_codes_in(title: str) -> set[str]:
    """A product name's model words, letters and digits together ("c100i", "a56", "520bt"), sizes left out."""
    return {w for w in re.findall(r"[a-z]*\d+[a-z0-9]*", title.lower())
            if re.search(r"[a-z]", w) and not _SPEC.fullmatch(w) and not re.fullmatch(r"\d+(?:gb|tb|g|k|ml|l|kg)", w)}


def _spec_claims_match(text: str, titles: list[str], about: bool = False) -> str:
    """The text's sentences (and bracketed asides) that give no spec of a product the cards contradict: the answer
    named the Realme C100i's battery 7000 mAh while its cards said 5000 (outside review 2026-12-15). The card is
    what the store's page says; the text must not say otherwise."""
    if not text or not titles or not _specs(text):
        return text

    def named(part: str) -> list[str]:
        if about:  # (a card's own line: about that card)
            return titles
        low = part.lower()
        return [t for t in titles if (codes := _model_codes_in(t)) and codes <= set(re.findall(r"[a-z0-9]+", low))]

    def fix(part: str) -> str:
        if _specs(part) and _specs_differ(part, named(part)):
            return ""
        return part
    # an aside "(7000 mAh)" goes alone, a whole sentence when it says it itself
    text = re.sub(r"\s?\(([^()]*)\)", lambda m: m.group(0) if not _specs(m.group(1)) or not _specs_differ(
        m.group(1), named(text[:m.start()].rsplit(".", 1)[-1] + m.group(1))) else "", text)
    return " ".join(x for x in (fix(x) for x in re.split(r"(?<=[.!؟?\n،])\s+", text)) if x.strip()).strip()


_TO_HER = re.compile(r"(?<![\u0600-\u06ff])(تأكد|اتأكد|راجع|شوف|اختار|جرب|بتدور|قول|تقدر|تحب|تختار|تشوف|تجرب|تتأكد)ي(?![\u0600-\u06ff])")
_SHE_ASKED = re.compile(r"(?<![\u0600-\u06ff])((?:اللي |ال)?(?:طلبت|اخترت|كتبت|حددت))ي(ه|ها)?(?![\u0600-\u06ff])")


def _no_gender(text: str) -> str:
    """"تأكدي من الأبعاد" said to a shopper nobody can see (live 2026-12-25, the prompt forbids it and a small model
    still wrote it): the form the rest of the site uses."""
    return _SHE_ASKED.sub(lambda m: m.group(1) + (m.group(2) or ""), _TO_HER.sub(r"\1", text or ""))


def match_cards(d: dict) -> dict:
    """Everything the answer says matches the cards it shows: the cheapest-price line is made from the cards sent
    (offers are dropped, added and re-ordered after it was written: a budget, a mix of brands, a page check), a card's
    note names no other price than its own, and the text names no brand that no card has and claims no find when no
    card is shown. Run on every answer and preview just before it goes to the page."""
    results = [r for r in d.get("results") or [] if isinstance(r, dict)]
    known_budget = {round(float(d[k])) for k in ("max_price", "min_price") if isinstance(d.get(k), (int, float))}
    changed = False
    for r in results:
        if r.get("note") and (note := _no_gender(r["note"])) != r["note"]:
            r["note"] = note
            changed = True
        if r.get("note") and (note := _note_matches(r["note"], _card_prices(r) | known_budget)) != r["note"]:
            r["note"] = note or None
            changed = True
        if r.get("note") and (note := clear_decimals(r["note"], [r.get("price"), r.get("old_price")])) != r["note"]:
            r["note"] = note
            changed = True
        # a card's line gives no spec its own name (the store's page) contradicts
        if r.get("note") and _specs_differ(r["note"], [str(r.get("title") or "")]):
            r["note"] = _spec_claims_match(r["note"], [str(r.get("title") or "")], about=True) or None
            changed = True
    titles = [str(r.get("title") or "") for r in results]
    brands = set().union(*(_brands_in(str(r.get("title") or "")) for r in results)) if results else set()
    brands |= _brands_in(" ".join(str(d.get(k) or "") for k in ("request", "query")))
    out = dict(d)
    summary = str(d.get("summary") or "")
    if (m := _LEAD.match(summary)) is not None:
        names = {f.name for f in fields(Product)}
        picks = [Product(**{k: v for k, v in r.items() if k in names}) for r in results
                 if isinstance(r.get("price"), (int, float))]
        pending = summary.startswith("لسه بنراجع")  # (a preview's lead stays one)
        summary = f"{_honest_summary('', picks, pending=pending)} {summary[m.end():]}".strip()
    summary = _spec_claims_match(_says_only(summary, brands, not results), titles)
    prices = [x for r in results for x in (r.get("price"), r.get("old_price"), r.get("coupon_price"))]
    summary = clear_decimals(_no_gender(summary), prices)  # "89,7" read as 897: piasters in words (mahdy, 2026-12-24)
    if summary != (d.get("summary") or ""):
        out["summary"] = summary
    if isinstance(d.get("understood"), str) and (
            u := _spec_claims_match(_says_only(_no_gender(d["understood"]), brands, not results), titles)) != d["understood"]:
        out["understood"] = u
    if isinstance(d.get("suggested_products"), list) and titles:  # "Realme C100i (7000 mAh)": the cards' spec stands
        names = [n if not isinstance(n, str) else _spec_claims_match(n, titles) or re.sub(r"\s*\([^)]*\)", "", n)
                 for n in d["suggested_products"]]
        if names != d["suggested_products"]:
            out["suggested_products"] = names
    if changed:
        out["results"] = results
    return out


def recheck_lost(before: dict, after: dict) -> bool:
    """A saved answer, checked again, lost offers that weren't sold out (their store turned us away just now, a page
    didn't open in time) and now has fewer than MIN_RESULTS: a new search does better than serving it thin (live
    2026-12-11: running shoes in 43, 2 offers saved, Amazon refusing the server a few minutes later: 0 offers shown,
    with no words at all)."""
    had, has = len(before.get("results") or []), len(after.get("results") or [])
    lost = had - has - (after.get("sold_out_dropped") or 0) + (before.get("sold_out_dropped") or 0)
    return has < min(had, MIN_RESULTS) and lost > 0


async def recheck(payload: dict) -> dict:
    """A saved answer (served again within a few hours): its prices are checked on the store pages again."""
    rows = payload.get("results") or []
    if not rows or not VERIFY_PICKS:
        return payload
    names = {f.name for f in fields(Product)}
    picks = [Product(**{k: v for k, v in r.items() if k in names}) for r in rows]
    extra = {id(p): {k: v for k, v in r.items() if k not in names} for p, r in zip(picks, rows)}
    shown, unchecked, gone = await checked_only(picks, payload.get("options") or "")
    lo, hi = _amount(payload.get("min_price")), _amount(payload.get("max_price"))
    shown, over = _keep_budget(shown, lo, hi)  # its price moved since
    asked = payload.get("query") or payload.get("request") or ""
    _label_other_models(shown, asked)  # (answers saved before)
    # a perfume's other line, edition or concentration goes from an answer saved before that check too
    shown, perfume_note = _perfume_line_up(shown, asked, {"queries": payload.get("queries") or []})
    summary = _honest_summary(payload.get("summary") or "", shown)
    if perfume_note and perfume_note not in summary:
        summary += perfume_note
    if not shown and unchecked and not summary.strip():  # (never an empty answer with no words)
        summary = _unconfirmed_line(unchecked)
    return {**payload, "results": [extra[id(p)] | p.to_dict() for p in _ordered(shown, payload.get("options") or "")],
            "unchecked": unchecked + [u for u in payload.get("unchecked") or [] if u not in unchecked],
            "count": len(shown), "summary": summary, "over_budget": over[:4] or payload.get("over_budget") or [],
            "sold_out_dropped": (payload.get("sold_out_dropped") or 0) + gone}


CATALOG_COVERS = 3  # offers of one store from our own price list that make its web search places go to other stores


def direct_domains(queries: list[str]) -> set[str]:
    """The stores whose own search page _store_search reads for these searches (none without an English word)."""
    if not any(re.search(r"[A-Za-z]", q) for q in queries):
        return set()
    return {trust.domain(t) for t in STORE_SEARCHES.get(market.current().code, [])}


def _without_own(famous: list[str], stocked: list[Product], direct: set[str]) -> list[str]:
    """The well-known stores to search on the web: those we already read ourselves for this request (CATALOG_COVERS+
    offers from our price list, or their own search page) are left out. All of them when nothing would be left."""
    counts: dict[str, int] = {}
    for p in stocked:
        counts[trust.domain(p.url)] = counts.get(trust.domain(p.url), 0) + 1
    own = {d for d, n in counts.items() if n >= CATALOG_COVERS} | direct
    return [d for d in famous if not any(trust._match(c, d) or trust._match(d, c) for c in own)] or famous


CATALOG_ENOUGH = 6  # offers from our own price list (in 2+ stores) that make one web search round enough
CATALOG_MAX = 15     # at most this many of them go to the judge (the web's shops need room too)
_LATIN_WORD = re.compile(r"[a-z0-9][a-z0-9+-]*[a-z0-9+]|[a-z0-9]")


CATALOG_WORDS_PROMPT = """A shopper in Egypt asked for: {request}
Our price list has the English product titles of big online stores (e.g. "Samsung Galaxy A55 5G 256GB 8GB RAM Navy",
"Fresh Automatic Washing Machine 7 Kg Silver"). Write 1-2 short English searches that would find this product's
titles there: brand and model if named, product type, the size or capacity the shopper gave. Never add a brand or a
spec the shopper didn't give.
Reply JSON: {{"queries": ["...", "..."]}}"""


def _latin_words(texts: list[str]) -> list[str]:
    words: list[str] = []
    for text in texts:
        for w in _LATIN_WORD.findall(str(text).lower()):
            if w not in _SEARCH_NOISE and (len(w) >= 3 or any(c.isdigit() for c in w)) and w not in words:
                words.append(w)
    return words


def _product_words(plan: dict) -> list[str]:
    """The planner's English description of the product ("Toshiba washing machine 8 kg"): words our price list's
    English titles use, with no extra LLM call. [] when it gave none."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    text = " ".join(w for k in ("brand", "model", "kind", "size") if (w := str(want.get(k) or "").strip()))
    return [text] if re.search(r"[a-zA-Z]", text) else []


async def _catalog_queries(request: str) -> list[str]:
    """The request only in Arabic (no planner, or it wrote no English): a light model writes the English words our
    price list's titles use, so the big stores' offers aren't skipped. [] when no model answers."""
    try:
        data = await llm.ask_json(CATALOG_WORDS_PROMPT.format(request=request[:300]), timeout=6, budget=8,
                                  prefer="bulk", step="catalog_words")
    except llm.LLMError as e:
        log.info("agent: no English words for the price list: %s", e)
        return []
    return [q for q in data.get("queries") or [] if isinstance(q, str) and q.strip()][:2]


def _catalog_offers(queries: list[str], codes: list[str], plan: dict | None = None) -> list[Product]:
    """Our price list's products that fit the request's words, best fit first (see catalog.offers). The list is
    read from the stores' English pages: the model numbers and the Latin words of the searches find them."""
    words = _latin_words(codes + queries)
    if not words:
        return []
    # the rarest words first: a model number ("a55", "15") or a brand finds the product, "phone" finds everything
    words.sort(key=lambda w: (not any(c.isdigit() for c in w), -len(w)))
    pool = _db_safe(catalog.offers, words[:6]) or []
    if not pool:
        return []
    picked = _varied(_fallback_pick(pool, codes + queries), plan, PER_MODEL_FIRST)
    return sorted(picked[:CATALOG_MAX], key=_paid)


SHELF_FINDS = 14   # offers of the shelf that join a search (cheapest first), each checked on its shop before it's shown
SHELF_EACH = 6     # ... for one of its search phrases


def _shelf_text(text: str) -> str:
    """The words of a search phrase that a title may have ("سعر iPhone 16 128GB مصر" -> "iphone 16 128gb")."""
    eng = english_words(_without_budget(text or ""))
    return " ".join(w for w in shelf.words(eng) if w not in _SEARCH_NOISE and not re.search(r"[\u0600-\u06ff]", w))


def _per_shop(found: list[Product], most: int, each: int = 3) -> list[Product]:
    out: list[Product] = []
    for p in found:
        if sum(q.store == p.store for q in out) < each:
            out.append(p)
    return out[:most]


def _shelf_finds(plan: dict, raw: str, texts: list[str], minp=None, maxp=None) -> list[Product]:
    """The shelf's offers for a planned search: what the shopper wrote, the planner's searches, and the products it
    suggested for a need."""
    names = [str(n) for n in plan.get("suggested_products") or []][:8]
    out: dict[str, Product] = {}
    for text in dict.fromkeys(filter(None, map(_shelf_text, [raw, *texts, *names]))):
        if len(shelf.words(text)) < 2 and not shelf.model_words(shelf.words(text)):
            continue  # ("samsung": everything of a brand is no answer)
        for p in _per_shop(shelf.find(text, minp=minp, maxp=maxp), SHELF_EACH):
            out.setdefault(p.url, p)
    return sorted(out.values(), key=_paid)[:SHELF_FINDS]


# The first offers, before any model has read the request: when the shopper names one model ("rtx 5060", "آيفون 16
# 128 جيجا"), the shelf's cheapest offers of it are opened on their shops right away. {"results", "ledger", "screen",
# "over", "task"} of this turn, shared by the turn and its search.
INSTANT: contextvars.ContextVar = contextvars.ContextVar("instant", default=None)
INSTANT_MAX = 8
INSTANT_WORDS = 7   # a longer message says more than a product's name: the planner reads it first
INSTANT_NOTE = "دي أول عروض لقيناها وأسعارها متأكدين منها من صفحة المتجر دلوقتي، ولسه بدور في باقي المتاجر..."
# names that all their games and parts carry too: only the planner can tell what is wanted
_PLATFORMS = re.compile(r"\b(?:ps[45]|playstation|xbox|nintendo|switch)\b")

_SET = re.compile(r"\b(?:bundle|combo|build|full pc)\b", re.I)  # sold with other things: the judge decides


def instant_offers(text: str) -> list[Product]:
    """The shelf's cheapest offers of the one model the message names, [] when it asks for anything else."""
    if "?" in (text or "") or "؟" in (text or ""):
        return []
    text = plain_request([text or ""])
    if len(text.split()) > INSTANT_WORDS:
        return []
    lo, hi, _ = budget_in(text)
    eng = _shelf_text(text)
    # (a word left in Arabic is something we didn't understand: "بديل", "احسن من")
    if re.search(r"[\u0600-\u06ff]", english_words(_without_budget(text))) or _PLATFORMS.search(eng) \
            or not shelf.model_words(shelf.words(eng)):
        return []
    from .pages import said_used  # (pages imports this module)
    found = [p for p in shelf.find(eng, minp=lo, maxp=hi) if not said_used(p.title) and not _SET.search(p.title)]
    if len(found) >= 3:  # a whole computer built around the processor asked for
        middle = sorted(p.price for p in found)[len(found) // 2]
        found = [p for p in found if p.price <= 3 * middle]
    return _per_shop(found, INSTANT_MAX, 2)


def start_instant(text: str) -> None:
    """Shows instant_offers as their shops confirm them, side by side with the planner (main._chat_turn_in_market)."""
    state = {"results": [], "ledger": None, "screen": {"n": 0}, "over": False}
    INSTANT.set(state)
    SCREEN.set(state["screen"])

    def show(done: list[Product]) -> None:
        if state["over"]:
            return
        firsts = sorted(done, key=_paid)
        state["results"] = [p.to_dict() for p in firsts]
        if state["ledger"] is not None:
            state["ledger"].note_named(state["results"])
        _partial({"results": state["results"], "count": len(firsts), "request": text, "understood": "",
                  "summary": _honest_summary("", firsts, pending=True), "note": INSTANT_NOTE}, grow=True)

    async def work() -> None:
        try:
            t = time.monotonic()
            found = await asyncio.to_thread(instant_offers, text)
            if found:
                await checked_only(found, quick=True, use_llm=False, on_checked=show)
                TIMES["instant"] = round(time.monotonic() - t, 1)
        except Exception as e:  # the search itself goes on
            log.warning("agent: instant offers failed: %s: %s", type(e).__name__, e)
    state["task"] = asyncio.create_task(work())


def end_instant() -> None:
    """The turn has its answer: nothing of the shelf's early offers may replace it."""
    if (state := INSTANT.get()) is not None:
        state["over"] = True
        _drop(state.get("task"))
        INSTANT.set(None)


_SEARCH_NOISE = {"price", "prices", "egypt", "سعر", "اسعار", "أسعار", "مصر", "في", "من", "the", "and", "for", "with",
                 "best", "buy", "online", "جنيه", "تحت", "عايز"}


INDEX_ROWS = 300  # products of our price list read for a request
INDEX_MAX = 12  # offers of the index shown first (checked on their pages) before any judge


def _squash_size(text: str) -> str:
    return re.sub(r"[^a-z0-9.]", "", (text or "").lower().replace("gigabyte", "gb").replace("inches", "inch")
                  .replace("kilo", "kg").replace("kgs", "kg"))


def _index_offers(plan: dict, minp=None, maxp=None) -> list[Product]:
    """The index's products whose attributes (what the LLM made of each title, offline) are what the planner says the
    shopper wants: the same kind, and the brand / size / model when the shopper named them. No LLM call, a database
    query: these are the first offers a shopper sees (each still checked on its own page before it's shown)."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = str(want.get("kind") or "").lower().strip() or _kind_said(plan.get("request") or "")
    if not kind:
        return []
    brand, size, model = (str(want.get(k) or "").lower().strip() for k in ("brand", "size", "model"))
    words = [w for w in ([model] if model else []) + ([brand] if brand else []) + [kind] if w]
    # the stores' own section of that kind too: a phone's title often says neither "phone" nor "smartphone"
    from . import pages  # (pages imports this module)
    sections = tuple(c for c, rx in pages._KIND_RE.items() if rx.search(kind))
    rows = _db_safe(db.catalog_like, words, market.current().code, time.time() - catalog.FRESH_HOURS * 3600,
                    INDEX_ROWS, time.time() - catalog.FOUND_DAYS * 86400, sections, minp, maxp) or []
    best = bool(plan.get("wants_best"))
    if best and maxp and len(rows) >= INDEX_ROWS:  # (the newest ones only: the top of the budget is read for itself)
        have = {r["url"] for r in rows}
        rows += [r for r in _db_safe(db.catalog_like, words, market.current().code,
                                     time.time() - catalog.FRESH_HOURS * 3600, INDEX_ROWS,
                                     time.time() - catalog.FOUND_DAYS * 86400, sections,
                                     max(minp or 0, WORTH_SHARE * maxp), maxp) or [] if r["url"] not in have]
    kind_words = set(kind.split())
    want_kinds = kinds_in(kind)
    want_part = wants_accessory(kind)
    out = []
    for r in rows:
        try:
            a = json.loads(r.get("attrs") or "{}")
        except ValueError:
            continue
        if not a or a.get("accessory"):
            continue
        their_kind = str(a.get("kind") or "").lower().split()
        theirs = set(their_kind)
        # the same kind in other words ("notebook", "business laptop", "laptop computer" are all laptops: a planner
        # writing one and the index the other found 2 laptops of 16 under 20,000, live 2026-12-10)
        alike = bool(want_kinds and not want_part and want_kinds == kinds_in(" ".join(their_kind)))
        if not theirs or not (alike or kind_words <= theirs or theirs <= kind_words):
            continue
        if not alike and their_kind[-1] != kind.split()[-1]:
            # the last word names what the product is: a "laptop table" or a "phone holder" isn't a laptop or a
            # phone (live 2026-12-04: a 197 EGP folding laptop table was the first "laptop" under 20,000)
            continue
        if not want_part and is_accessory(r["title"]) or not same_kind(r["title"], kinds_in(kind)):
            continue
        if brand and str(a.get("brand") or "").lower() != brand:
            continue
        if size and _squash_size(size) not in (_squash_size(a.get("size") or ""), ) \
                and _squash_size(size) not in _squash_size(r["title"]) \
                and not any(about_size(r["title"], n, u) for n, u in wanted_sizes(english_words(size))):
            continue  # (a fridge asked in feet whose title gives its liters, about that size, stays)
        p = Product(store=r["store"], title=r["title"], price=r["price"], url=r["url"], image=r["image"] or None,
                    old_price=r["old_price"])
        if model and not _names_code(p, [model]):
            continue
        if (maxp is not None and p.price > maxp) or (minp is not None and p.price < minp):
            continue
        if r.get("trust") is None and r.get("category") != db.FOUND:
            p.trusted, p.trust_score, p.trust_signals = True, 100, ["متجر مشهور"]
        else:
            p.trusted, p.trust_score = trust.is_known(r["url"]), r.get("trust")
            if not p.trusted and (p.trust_score or 0) < MIN_TRUST:
                continue
        out.append(p)
    out = sorted({p.url: p for p in out}.values(), key=_paid)
    # a need ("موبايل كويس للتصوير في حدود 12 ألف"): the products the planner picked for that need first, not the
    # cheapest phones of the kind (live 2026-11-26: entry phones shown for a camera request)
    # Only when the picked products give enough offers: 2 of them alone left a study laptop under 20,000 with 1
    # result while 14 other laptops in the budget waited (live 2026-12-10); the judge still decides which fit
    fits = [p for p in out if _suggested(p.title, plan)] if plan.get("need_based") and not best else []
    if len(fits) >= MIN_RESULTS:
        out = fits
    elif fits:
        out = fits + [p for p in out if p not in fits]
    # several stores and, for a need, several models: not the 12 cheapest colors of one phone in one store. A store
    # whose pages turn us away now doesn't count: when one store is left, it fills the places
    out = _reachable_first(out)
    stores = {p.store for p in out if not refusing(p.url)}
    cap = PER_STORE_FIRST // 2 if len(stores) > 1 else INDEX_MAX
    by_store: dict[str, int] = {}
    picked = []
    # ("أحسن موبايل": one offer a model, for more models; their cheaper offers are looked up later)
    for p in _varied(out, plan, 1 if best else PER_MODEL_SHOWN):
        if by_store.get(p.store, 0) < cap:
            by_store[p.store] = by_store.get(p.store, 0) + 1
            picked.append(p)
    return picked[:INDEX_MAX]


_OPTION_WORDS = {"لون", "مقاس", "موديل", "سعه", "مساحه", "رام", "جيجا", "جيجابايت", "تيرا", "size", "color", "colour",
                 "model", "storage", "gb", "tb", "ram"}


# a size or amount: a number with a unit of measure ("180 L", "14 قدم", "55 inch"), not a model number ("RTX 4060")
_UNITS = (r"l|lt|ltr|liters?|litres?|لتر|ft|feet|foot|cu|cubic|قدم|cm|mm|m|meters?|سم|مم|متر|inch|inches|in|بوصه|بوصة|"
          r"kg|kgs|kilos?|كيلو|كجم|كغ|g|gm|grams?|جرام|جم|ml|مل|ملي|w|watts?|وات|mah|gb|جيجا|tb|تيرا|hp|حصان|persons?|people|"
          r"seats?|افراد|فرد|اشخاص|places?|كرسي|كراسي|pieces?|pcs|قطعه|قطعة|قطع")
_AMOUNT = re.compile(rf"(?<![\w.])(\d+(?:[.,]\d+)?)\s*({_UNITS})(?![^\W\d_])", re.I)
# a requirement that is a floor or a ceiling ("5000 mAh or more", "8GB+") is what the need demands, not a guess
_BOUND = re.compile(r"\bor (?:more|less|above|below|higher|lower|bigger|larger|smaller|better|newer)\b|"
                    r"\bat (?:least|most)\b|\bminimum\b|\bmaximum\b|\bmin\b|\bmax\b|\bup to\b|\d\s*\w*\+|[<>≤≥]|"
                    r"\b(?:over|under|above|below)\b", re.I)
_NUMBER_WORDS = {"واحد": 1.0, "واحده": 1.0, "حصان": 1.0, "اتنين": 2.0, "اثنين": 2.0, "تلاته": 3.0, "ثلاثه": 3.0,
                 "اربعه": 4.0, "خمسه": 5.0, "سته": 6.0, "سبعه": 7.0, "تمانيه": 8.0, "ثمانيه": 8.0, "تسعه": 9.0,
                 "عشره": 10.0, "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0, "five": 5.0, "six": 6.0,
                 "seven": 7.0, "eight": 8.0, "nine": 9.0, "ten": 10.0, "half": 0.5}


def _num(text: str) -> float:
    return float(text.replace(",", "") if "," in text and len(text.split(",")[-1]) == 3 else text.replace(",", "."))


def _said_numbers(said: str) -> set[float]:
    """The numbers in the shopper's own messages, in digits or words ("22 ألف" is 22 and 22000, "حصان ونص" 1.5)."""
    text = _fold(said).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,."))
    out = set()
    for m in re.finditer(r"\d+(?:[.,]\d+)?", text):
        n = _num(m.group())
        out |= {n, n * 1000}
    words = re.findall(r"[^\W\d_]+", text)
    out |= {n for w in words for k, n in _NUMBER_WORDS.items() if w in (k, "و" + k, "ال" + k)}
    if any(w in ("نص", "ونص", "نصف", "ونصف") for w in words):  # "حصان ونص" = 1.5 HP, "2 ونص" = 2.5
        out |= {n + 0.5 for n in out | {1.0} if n < 100}
    if any(w in ("ربع", "وربع") for w in words):
        out |= {n + d for n in out | {1.0} if n < 100 for d in (0.25, 0.75, -0.25)}
    return out


_AMOUNT_LEAD = (r"(?:(?:يقدر|تقدر|بيقدر|بتقدر|يكون|تكون)\s+)?(?:(?:يتحمل|يستحمل|يشيل|تتحمل|تستحمل|تشيل|بيتحمل|بتتحمل|بيشيل|بتشيل)\s+)?"
                r"(?:(?:وزن|بوزن|سعة|سعه|بسعة|بسعه|حمولة|حموله|قدرة|قدره|بقدرة|بقدره|طول|عرض|مقاس)\s+)?"
                r"(?:(?:أكبر|اكبر|أكتر|اكتر|أكثر|اكثر|أقل|اقل|فوق|تحت|حوالي|حوالى|لحد|حتى|على الأقل|علي الاقل)\s+)?"
                r"(?:(?:من|لـ?)\s*)?")


_LOOK_FOR = re.compile(r"(?:ه|ب|هن|بن)(?:دو[ّ]?ر|بحث|جيب)|(?:دو[ّ]?رت|بحثت|لقيت)")
_AMOUNT_TAIL = (r"\s+(?:(?:أو|او|و)\s*(?:أكثر|اكثر|أكتر|اكتر|أكبر|اكبر|أقل|اقل|أعلى|اعلى)|فما فوق|فأكثر|فاكثر|على الأقل|"
                r"علي الاقل)(?![^\W\d_])")


def _without_amounts(text: str, drop: set[float]) -> str:
    """The understood line without the amounts in `drop`. A sentence holding one goes whole: cutting the number out
    left half sentences ("بتتحمل، ومتصممة للماكينات الكبيرة (15.6 إلى )", live 2026-12-20). When the sentence that
    says what we look for goes, its words are kept without the amount and the words leading to it ("يقدر يتحمل وزن
    أكبر من 20 كجم أو أكثر"). '' when nothing is left (the caller writes a line)."""
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))

    def has(x: str) -> bool:
        return any(_num(m.group(1)) in drop for m in _AMOUNT.finditer(_fold(x)))

    def cut(m: re.Match) -> str:
        return " " if _num(m.group(1)) in drop else m.group(0)
    sentences = [x for x in re.split(r"(?<=[.؟?!])\s+", text.strip()) if x]
    out = []
    for x in sentences:
        if not has(x):
            out.append(x)
        elif _LOOK_FOR.search(x):  # "هدوّر على ..." is the line's point: kept, without the amount
            x = re.sub(r"\s*\([^()]*\)", lambda m: "" if has(m.group(0)) else m.group(0), x)
            x = re.sub(rf"(?:(?<=\s)|^){_AMOUNT_LEAD}(\d+(?:[.,]\d+)?)\s*(?:{_UNITS})(?![^\W\d_])(?:{_AMOUNT_TAIL})?",
                       cut, x, flags=re.I)
            x = re.sub(r"\s+([،,.؟?!])", r"\1", re.sub(r"\s+", " ", x)).strip()
            x = re.sub(r"([،,])\s*(?=[،,.])", "", x)
            if not has(x):
                out.append(x)
    return " ".join(out).strip()


def _soften_guesses(plan: dict, said: str) -> None:
    """A size or amount the shopper never wrote, in a requirement that is no floor or ceiling, is the planner's guess
    from a vague word: a preference (results ordered by it), not a requirement every match must meet, and not a search
    word. Live 2026-12-10: "تلاجة لبيت صغير في حدود 22 ألف" then "عايزها نو فروست" was planned as "180 L": the
    judge made every 338-440 L NoFrost fridge under 22k an alternative ("مفيش تطابق مؤكد") and the searches for
    180 L found 4 offers instead of 9. Any product, any unit: what the shopper wrote stays a requirement."""
    have = _said_numbers(said)

    def guessed(text: str) -> set[float]:
        return {_num(m.group(1)) for m in _AMOUNT.finditer(_fold(text))} - have
    def specs(text: str) -> set[str]:  # "Core i5 or better", "16GB RAM or more": spec words the shopper never wrote
        return {t for t in re.findall(r"(?<![\w.])[a-z]*\d+(?:[.,]\d+)?[a-z]*(?![\w.])", _fold(text).lower())
                if any(_num(n) not in have for n in re.findall(r"\d+(?:[.,]\d+)?", t))}
    budget = isinstance(plan.get("max_price"), (int, float)) and plan["max_price"] > 0
    keep, drop, cut, floors = [], set(), set(), set()
    soft = [x.strip()[:160] for x in plan.get("preferences") or [] if isinstance(x, str) and x.strip()]
    for r in _strs(plan.get("requirements"), 12, 160):
        if (g := guessed(r)) and not _BOUND.search(r):
            soft.append(r)
            drop |= g
        elif budget and (t := specs(r)):
            # a floor the planner read from the use ("للجامعة" -> Core i5, 16GB) is no requirement when the shopper
            # gave a budget: their budget is what they said (live 2026-12-11: "لابتوب للجامعة في حدود 18 ألف" judged
            # every new Celeron laptop unfit for a Core i5 nobody asked for, and searched "Core i5": 0 results)
            soft.append(r)
            cut |= t
        elif g:  # a floor the need demands ("battery 5000 mAh or more") stays for the judge, but it is the planner's
            # number, not the shopper's: never a search word nor a claim to the shopper (live 2026-12-20: "حامل لاب
            # قوي يتحمل لابي التقيل" was told "يتحمل وزن أكبر من 20 كجم" and searched "20 كجم", which no stand
            # title says, so the no-model fallback kept no offer at all)
            keep.append(r)
            floors |= g
        else:
            keep.append(r)
    plan["requirements"], plan["preferences"] = keep, soft[:6]
    product = plan.get("product")
    if isinstance(product, dict) and isinstance(product.get("size"), str) and (g := guessed(product["size"])):
        drop |= g
        product["size"] = None
    if cut:
        def uncut(text: str) -> str:
            for t in cut:
                text = re.sub(rf"(?<![\w.]){re.escape(t)}(?![\w.])", " ", text, flags=re.I)
            return re.sub(r"\s+", " ", text).strip()
        for k in ("web_queries", "queries"):
            if isinstance(plan.get(k), list):
                plan[k] = [q for q in (uncut(q) for q in plan[k] if isinstance(q, str)) if q]
        log.info("agent: %s never said by the shopper who gave a budget: preferences, not requirements", sorted(cut))
    # an amount the planner wrote only into the searches is its guess too (live 2026-12-20: "يتحمل 20 كيلو" was in
    # the web query alone, and the no-model fallback then needed "20" in every title)
    searched = [q for k in ("web_queries", "queries") for q in plan.get(k) or [] if isinstance(q, str)]
    drop |= floors | guessed(" ".join(searched + [str(plan.get("request") or "")]))
    if isinstance(plan.get("understood"), str):  # what we tell the shopper we understood says only their numbers
        hide = drop | guessed(plan["understood"])
        if hide and (u := _without_amounts(plan["understood"], hide)) != plan["understood"]:
            log.info("agent: %s never said by the shopper: out of the understood line", sorted(hide))
            plan["understood"] = u or shopper_text(f"تمام، بدوّرلك على {plan.get('request') or ''}".strip(), [])
    if not drop:
        return
    log.info("agent: %s never said by the shopper: a preference, not a requirement or a search word", sorted(drop))

    def without(text: str) -> str:  # "ثلاجة نو فروست سعة 180 لتر سعر مصر" -> "ثلاجة نو فروست سعر مصر"
        def cut(m: re.Match) -> str:
            return " " if _num(m.group(2)) in drop else m.group(0)
        text = re.sub(rf"(?:(?<=\s)|^)((?:capacity|size)\s*|{_AMOUNT_LEAD})(\d+(?:[.,]\d+)?)\s*(?:{_UNITS})"
                      r"(?![^\W\d_])", cut, text, flags=re.I)
        return re.sub(r"\s+", " ", text).strip()
    for k in ("web_queries", "queries"):
        if isinstance(plan.get(k), list):
            plan[k] = [q for q in (without(q) for q in plan[k] if isinstance(q, str)) if q]
    if isinstance(plan.get("request"), str):
        plan["request"] = without(plan["request"]) or plan["request"]


def shopper_named(option: str, said: str) -> bool:
    """A size/color option the planner read is something the shopper wrote ("لون أسود" when they said "اسود"), not
    one it made up: live 2026-11-26 an AC search showed "check white, model AY-A12ZSE, ..." on every offer, words the
    shopper never wrote. A word of the option (not "لون"/"مقاس"...) or its number must be in their messages."""
    have = _fold(said).translate(_AR_DIGITS)  # (written "مقاس ٤٣": live 2026-12-14 the size was never checked)
    words = [_fold(w).translate(_AR_DIGITS) for w in re.split(r"[\s،,/]+", option or "") if w]
    words = [w[2:] if w.startswith("ال") and len(w) > 4 else w for w in words if w not in _OPTION_WORDS]
    for w in words:
        if re.fullmatch(r"\d+(?:\.\d+)?", w):
            if re.search(rf"(?<![\d.]){re.escape(w)}(?![\d.])", have):
                return True
        elif len(w) >= 2 and (w in have or _stem(w) in have):
            return True
    return False


def _shelf_firsts(stocked: list[Product], raw: str, plan: dict, minp=None, maxp=None) -> list[Product]:
    """When the index has nothing with the attributes asked for (most titles aren't read by a model yet), our price
    list's offers that are clearly the brand, kind and size the shopper wrote: shown in seconds like the index's,
    instead of after the whole first round (live 2026-11-26: first offers at 36-62 s). For a need ("good camera
    phone") only the products the planner suggested for it, never just the cheapest of the kind."""
    eng = english_words(_without_budget(raw))
    if not eng or not stocked:
        return []
    out = [p for p in stocked if _matches_request(p, eng) and (wants_accessory(eng) or not _is_part(p.title))
           and (maxp is None or p.price <= maxp) and (minp is None or p.price >= minp)]
    if plan.get("need_based"):
        out = [p for p in out if _suggested(p.title, plan)]
    out, _ = _heard_first(out, raw)
    by_store: dict[str, int] = {}
    picked = []
    for p in _varied(sorted(out, key=_paid), plan, PER_MODEL_SHOWN):
        if by_store.get(p.store, 0) < PER_STORE_FIRST // 2:
            by_store[p.store] = by_store.get(p.store, 0) + 1
            picked.append(p)
    return picked[:INDEX_MAX]


def _suggested(title: str, plan: dict) -> bool:
    """The title is one of the products the planner suggested for the shopper's need: most of that product's words
    (70%, and every model number in it) are in the title."""
    return any(_is_product(title, name) for name in plan.get("suggested_products") or [])


_SPEC_UNIT = r"(?:gb|tb|g\b|mp|mah|w\b|hz|جيجا|تيرا|ميجا|وات)"


def _is_product(title: str, name: str) -> bool:
    """The title is that product: most of its name's words (70%, and every model number in it) are in the title.
    The spec the planner wrote in brackets ("Samsung Galaxy A36 5G (50MP camera AMOLED)") is why it fits, not part
    of the name that titles have. Two phones whose names we can read are compared by those (live 2026-12-23: with
    "OnePlus 12" suggested, every "12GB" phone counted as that one model, so a Xiaomi 17T was never shown beside an
    Honor X9d)."""
    have = _squash_size(title)
    name = re.sub(r"\([^)]*\)?|\[[^\]]*\]?", " ", str(name or "")).lower()
    name = re.sub(rf"(\d)\s+(?={_SPEC_UNIT})", r"\1", name)
    words = [_squash_size(w) for w in re.split(r"[\s,/()+-]+", name) if _squash_size(w)]
    if not words:
        return False
    codes = [w for w in words if re.search(r"\d", w)]
    if not all(c in have for c in codes) or sum(w in have for w in words) < max(1, round(len(words) * 0.7)):
        return False
    if any(c.isdigit() for c in codes):  # a bare number is in half the titles: it must be the product's own there
        said, names = english_words(title).lower(), [w for w in words if w not in codes]
        if names and not any(w in _squash_size(said) for w in names):
            return False
        if not all(re.search(rf"(?<![\d.]){c}(?![\d.]|\s*{_SPEC_UNIT})", said) for c in codes if c.isdigit()):
            return False
    return not (device_model(title) and device_model(name)) or _same_device(title, name)


async def _index_first(found: list[Product], options: str, raw: str, plan: dict, judged: dict,
                       minp=None, maxp=None) -> list[Product]:
    """The index's offers, checked on their own pages, sent to the shopper right away (before any judge). The judge
    still sees them with the rest: the next answer replaces these if it drops one."""
    t = time.monotonic()

    def show(done: list[Product]) -> None:  # each offer as soon as its own page confirmed it
        if not judged.get("sent"):
            _preview(done, plan, raw, options, INDEX_NOTE)
    shown, _, _ = await checked_only([Product(**{f.name: getattr(p, f.name) for f in fields(p)}) for p in found],
                                     options, on_checked=show)
    TIMES["index_first"] = round(time.monotonic() - t, 1)
    shown = _keep_budget(shown, minp, maxp)[0]  # the price on its page just now must be in the budget
    log.info("agent: %d of %d index offers checked in %.1fs", len(shown), len(found), time.monotonic() - t)
    if shown:
        show(shown)  # (shown already as they were confirmed; this one only if none was)
    return shown


def _fallback_pick(pool: list[Product], queries: list[str], keep: float = 0.6, only_said: bool = False) -> list[Product]:
    """No model could judge: keep the candidates whose title has the distinctive words of one of the searches.
    A word every candidate shares ('55', 'inch', 'tv') says little; a rarer one ('samsung') decides, so other
    brands or grades drop out without any product-specific rule. Cheapest first."""
    import math
    titles = [set(re.findall(r"\w+", p.title.lower())) for p in pool]
    n = len(pool)

    def weight(w: str) -> float:
        return math.log((n + 1) / (sum(w in t for t in titles) + 0.5))
    best = [0.0] * n
    for q in queries:
        words = {w for w in re.findall(r"\w+", q.lower()) if w not in _SEARCH_NOISE and (len(w) > 1 or w.isdigit())}
        if only_said:
            said = {w for w in words if any(w in t for t in titles)}
            if len(said) < 2 or any(re.search(r"\d", w) for w in words - said):
                continue  # (a model or size no title has, "a56": never another model in its place)
            words = said
        total = sum(max(weight(w), 0.05) for w in words)
        if not total:
            continue
        for i, t in enumerate(titles):
            best[i] = max(best[i], sum(max(weight(w), 0.05) for w in words if w in t) / total)
    got = sorted((p for p, s in zip(pool, best) if s >= keep), key=_paid)
    if not got and not only_said:
        # none kept: a word no candidate has at all (a city, "showroom") tells none of them apart and only made every
        # score too low (live 2026-12-14: "انتريه مودرن دمياط", models busy, 0 of 15 living-room sets shown). Those
        # words left out; the brand and size the shopper wrote are still required after this (_matches_request)
        return _fallback_pick(pool, queries, keep, only_said=True)
    return got


HEAD_SHARE = 0.25  # a request word in this share of the candidates' titles names the kind of product searched


_GIRLS, _BOYS = re.compile(r"\bgirls?\b|بنات|بنوت", re.I), re.compile(r"\bboys?\b|ولاد|أولاد|اولاد", re.I)


def _clothes_pick(pool: list[Product], request: str) -> list[Product]:
    """No model could judge a clothes request that names no garment ("لبس أطفال بناتي خروج شتوي"): the clothes for
    the same people, whatever the garment is called ("ترنج بناتي", "Girls Fur Set"), which share no word with the
    request (live 2026-12-26: 1 of 69 kept). A garment it does name is kept to. Cheapest first."""
    who, kind = local_brands.gender_of(request), local_brands.asked_kind(request)
    if not who or not (kind or local_brands._CLOTHES.search(request)):
        return []
    girls, boys = bool(_GIRLS.search(request)), bool(_BOYS.search(request))

    def fits(title: str) -> bool:
        k = local_brands.kind_of(title)
        if not k or (k != kind if kind else k in ("bag", "accessory", "shoes", "underwear", "swim")):
            return False
        if girls != boys and (_BOYS if girls else _GIRLS).search(title) and not (_GIRLS if girls else _BOYS).search(title):
            return False
        return local_brands.gender_of(title) == who
    return sorted((p for p in pool if fits(p.title)), key=_paid)


def _head_noun_pick(pool: list[Product], queries: list[str]) -> list[Product]:
    """No model could judge and the word scores kept too few: the Arabic titles that START with the product's own
    name. That name is the request's word most candidates share (they all came from searches for it), and an Arabic
    title names its product first: "انتريه نوفا" is a living-room set, "ترابيزه انتريه" a table for one (live
    2026-12-14: "انتريه مودرن", 1 of 58 kept, the style word "مودرن" outweighed the name). A model number or size the
    request has must be in the title too. Cheapest first."""
    def words(text: str) -> list[str]:
        return [w.removeprefix("ال") for w in re.findall(r"\w+", query_fold(text))]
    titles = [words(p.title) for p in pool]
    n = len(pool)
    for q in queries:
        asked = [w for w in dict.fromkeys(words(q)) if w not in _SEARCH_NOISE and (len(w) > 2 or w.isdigit())]
        heads = {w for w in asked if re.search(r"[\u0621-\u064a]", w)
                 and sum(w in t for t in titles) >= max(2, HEAD_SHARE * n)}
        musts = [w for w in asked if re.search(r"\d", w)]
        if not heads:
            continue
        return sorted((p for p, t in zip(pool, titles) if t and t[0] in heads and all(m in t for m in musts)),
                      key=_paid)
    return []


OUTLIER_RATIO = 0.6  # a match under 60% of the typical (median) price of the other matches looks wrong
UNIT_ERROR = 10     # over 10x the typical price of the other matches: a listing in the wrong unit
TOO_CHEAP = 0.5      # under half of what the judge says a genuine new one costs: likely a copy or a listing mistake


TOO_DEAR = 1.8  # over 1.8x the middle price of the other stores for the same item: said on its card


def _same_item(p: Product, q: Product) -> bool:
    """Two offers that can be priced against each other: not a perfume's EDT against its EDP, nor two models of one
    line by their codes (live 2026-12-29: Oraimo's SpaceBox OBS-382 at 987 "may be a copy" and its SpaceBox Active
    OBS-680 at 2,500 "overpriced", each against the other's prices)."""
    a, b = concentration(p.title), concentration(q.title)
    if a and b and a != b:
        return False
    a, b = _maker_codes(p.title), _maker_codes(q.title)
    return not any(line in b and not a[line] & b[line] for line in a)


def _maker_codes(title: str) -> dict[str, set[str]]:
    """The maker's model codes a title gives, by their letters ("OBS‑382", "OBS_382", "OBS-382-BK": {"obs": {"382"}})."""
    out: dict[str, set[str]] = {}
    for line, n in re.findall(r"(?<![a-z0-9])([a-z]{2,5})[-_\u2010-\u2015]?(\d{3,5})(?!\d)", title.lower()):
        out.setdefault(line, set()).add(n)
    return out


def _one_product(plan: dict | None, codes: list[str] | None = None) -> bool:
    """The shopper named one product (a brand or a model), not only a kind ("running shoes 43"): only then are the
    offers the same thing, to be priced against each other."""
    want = (plan or {}).get("product")
    if not isinstance(want, dict) or not str(want.get("kind") or "").strip():
        return True  # (no reading of the product: as before, the offers are taken as one product)
    return bool(codes or str(want.get("brand") or "").strip() or str(want.get("model") or "").strip())


def _flag_price_outliers(picks: list[Product], typical: float | None = None, one_product: bool = True) -> None:
    """Safety net after the judge: an offer far below what every other store asks for the same product (or, with
    few offers, far below what the judge says a genuine new one costs in Egypt) is usually a copy, a listing
    mistake, another variant or a used item. Keep it, but say so and never call it the best deal.
    For a kind only (`one_product` False) the offers are different products at different prices: a 390 no-name
    sneaker isn't a copy of a 2,400 Adidas, nor the Adidas "overpriced" (live 2026-12-10, six cards all flagged).
    Only a price that is no price at all (a tenth of a genuine one) goes; copies are _flag_copies' job."""
    if not picks:
        return
    if not one_product:
        for p in list(picks) if typical else []:
            if _paid(p) * UNIT_ERROR < typical:
                picks.remove(p)
                log.info("agent: dropped %s at %s (a genuine one costs about %s): not a real price", p.store, _paid(p),
                         typical)
        return
    # a tenth of what a genuine one costs is not a price: a placeholder ("100" on a call-for-price or sold-out page),
    # a deposit or an accessory. Only the judge's typical price can tell (the others may all carry the same placeholder)
    for p in list(picks) if typical else []:
        if _paid(p) * UNIT_ERROR < typical:
            picks.remove(p)
            log.info("agent: dropped %s at %s (a genuine one costs about %s): not a real price", p.store, _paid(p), typical)
    # alternatives are other products: only what a genuine one costs applies to them, the other stores' prices
    # are compared among the exact offers only
    same = [p for p in picks if not p.alternative]
    # 10x what the others (or a genuine one) cost is a unit mistake (piasters read as pounds, a bulk lot): never
    # a real offer for the same thing, so it goes
    for p in list(same):
        others = sorted(_paid(q) for q in same if q is not p)
        ref = others[len(others) // 2] if others else typical
        if ref and _paid(p) > UNIT_ERROR * ref:
            picks.remove(p)
            same.remove(p)
            log.info("agent: dropped %s at %s (about %s elsewhere): wrong unit", p.store, _paid(p), ref)
    if not picks:
        return
    for p in picks:
        # the same item only: a perfume's EDT isn't priced like its EDP
        alike = [q for q in same if _same_item(p, q)]
        others = sorted(_paid(q) for q in alike if q is not p) or sorted(_paid(q) for q in alike)
        median = others[len(others) // 2] if others else None
        if len(alike) >= 3 and not p.alternative and median and _paid(p) > TOO_DEAR * median:
            # far dearer than every other store for the same item (live 2026-12-02: Sauvage 100 ml at 19,200 where
            # others ask 7,000-9,000): its price is real (checked on its page), so it stays, said plainly, never a deal
            p.best_deal = False
            p.note = (f"السعر أعلى بكتير من نفس المنتج في المتاجر التانية هنا (حوالي {median:,.0f} ج.م)، ممكن يكون "
                      "حجم أو إصدار مختلف أو سعر مبالغ فيه. قارن قبل ما تشتري.")
            log.info("agent: dear outlier %s %s (others about %s)", p.store, _paid(p), median)
            continue
        if len(alike) >= 3 and not p.alternative and _paid(p) < OUTLIER_RATIO * median:
            ref, where = median, "المتاجر التانية هنا"  # the other offers' prices were checked on their pages
        elif typical and _paid(p) < TOO_CHEAP * typical and not p.other_model:
            ref, where = typical, ""  # the judge's estimate: never shown as a price
        else:
            continue
        p.unconfirmed = p.suspect = True
        p.best_deal = False
        usual = f"من سعره في {where} (حوالي {ref:,.0f} ج.م)" if where else "من سعره المعتاد"
        p.note = (f"السعر أقل بكتير {usual}، ممكن يكون تقليد أو غلط في الإعلان أو "
                  "موديل/حالة مختلفة. اتأكد من صفحة المنتج والمتجر قبل الشراء.")
        log.info("agent: price outlier %s %s (reference %s)", p.store, _paid(p), ref)


COPY_RATIO = 0.45  # a smaller shop's price under this share of what the big stores ask for the same named product
COPY_COMPARABLES = 2  # ... measured on at least this many big-store offers
_GENERIC = {"men", "mens", "women", "womens", "unisex", "adult", "adults", "kids", "boys", "girls", "shoes", "shoe",
            "sneakers", "sneaker", "running", "walking", "casual", "sport", "sports", "size", "black", "white", "grey",
            "gray", "blue", "red", "green", "pink", "navy", "beige", "brown", "new", "original", "with", "for", "and",
            "the", "edition", "color", "colour", "pack", "set", "egypt", "high", "low", "top", "pro", "plus", "max"}


COPY_SHOP_PREFIX = "__copyshop__:"  # `searches` rows: shops whose branded items were far under the big stores
COPY_SHOP_DAYS = 30


def _copy_shop(shop: str) -> bool:
    try:
        return bool(shop) and db.cached_search(COPY_SHOP_PREFIX + shop, COPY_SHOP_DAYS * 86400) is not None
    except Exception:  # (no database)
        return False


def _remember_copy_shop(shop: str) -> None:
    try:
        if shop:
            db.save_search(COPY_SHOP_PREFIX + shop, market.current().code, {"shop": shop, "at": time.time()})
    except Exception as e:
        log.info("agent: copy shop not saved: %s", e)


def _name_words(title: str) -> list[str]:
    """The words that name a product in a title (its brand and line: "nike", "air", "97"), not its kind or colour."""
    words = re.findall(r"[a-z]{3,}|\d{2,}", _fold(title or ""))
    return list(dict.fromkeys(w for w in words if w not in _GENERIC))[:4]


def _flag_copies(picks: list[Product], pool: list[Product]) -> None:
    """A smaller shop's offer far under what the big stores (Amazon, Jumia, B.TECH, the brand's...) ask for the same
    named product is likely a copy, whatever the shopper asked: an "Air Max 97 Nike" at 720 in a shoe shop, marked the
    best deal for "running shoes 43", while the big stores sell that line for thousands (live 2026-12-10). The big
    stores' prices come from this search's own candidates and our price list (never shown as prices). It stays,
    marked "may not be genuine", after the genuine ones and never the best deal."""
    big = [q for q in pool if q.price and (q.trusted or trust.is_known(q.url))]
    for p in picks:
        if p.suspect or p.alternative or p.trusted or trust.is_known(p.url) or not _paid(p):
            continue
        name = _name_words(p.title)
        if len([w for w in name if not w.isdigit()]) < 2:
            continue
        alike = [q for q in big if all(w in set(_name_words(q.title)) | set(re.findall(r"[a-z]+|\d+", _fold(q.title)))
                                       for w in name)]
        if len(alike) < COPY_COMPARABLES:
            try:
                alike += [q for q in catalog.offers([" ".join(name[:2])]) if q.trusted and q.price
                          and all(w in _fold(q.title) for w in name)]
            except Exception as e:  # (no database: the search's own offers only)
                log.info("agent: copy check without the price list: %s", e)
        prices = sorted({round(_paid(q)) for q in alike if _paid(q)})
        shop = trust.domain(p.url)
        if len(prices) < COPY_COMPARABLES:
            if _copy_shop(shop):
                # no big store's price for this name now, but this shop's branded items were far under them before
                # (live 2026-12-10: the same shoe shop's "Nike Air Force 1 High" at 360, a day after its Air Max 97 at 720)
                p.unconfirmed = p.suspect = True
                p.best_deal = False
                p.note = ("ممكن يكون مش أصلي: المتجر ده عروضه لماركات معروفة كانت أرخص بكتير من المتاجر الكبيرة. "
                          "اتأكد إنه أصلي قبل ما تشتري.")
                log.info("agent: likely copy %s at %s (shop known for prices far under the big stores)", p.store, _paid(p))
            continue
        median = prices[len(prices) // 2]
        if _paid(p) < COPY_RATIO * median:
            p.unconfirmed = p.suspect = True
            p.best_deal = False
            p.note = (f"ممكن يكون مش أصلي: المتاجر الكبيرة بتبيع نفس الاسم بحوالي {median:,.0f} ج.م، وده أرخص بكتير. "
                      "اتأكد إنه أصلي قبل ما تشتري.")
            log.info("agent: likely copy %s at %s (big stores about %s for %s)", p.store, _paid(p), median, name)
            _remember_copy_shop(shop)


BUSY_NOTE = "الموديلات الذكية مشغولة دلوقتي، فدورتلك بالكلام اللي كتبته زي ما هو."
FILLER = {"دورلي", "دورلى", "شوفلي", "شوفلى", "هاتلي", "هاتلى", "ابحثلي", "ابحث", "دور", "طول", "بسرعه", "بسرعة",
          "حاجه", "حاجة", "انا", "عايزه", "عاوزه", "محتاج", "محتاجه", "لو", "سمحت", "please", "search"}
_DIACRITICS = re.compile(r"[\u064b-\u0652\u0640]")  # tashkeel and tatweel: "دوّرلي" -> "دورلي"


def plain_request(texts: list[str]) -> str:
    """What the shopper asked for, without a model: their messages in order (each once), without filler words
    like 'دورلي على طول' (often a tapped option), so a web search finds the product itself. The newest budget they
    wrote stays whole at the end: taken word by word, "من 20 الف ل 40 الف جنيه" was left as "20 الف ل 40" and read as
    14,000-21,000 (live 2026-12-23)."""
    from .query import STOPWORDS
    seen, words = set(), []
    budget = latest_budget(" | ".join(texts))[2]
    for text in texts:
        text = _without_budget(text) if budget and budget_in(text)[2] else text
        for w in phrased(_DIACRITICS.sub("", box_as_word(text))).split():  # "جي بي ال" kept as one word, "jbl"
            k = w.strip(".,!?؟،").lower()
            if k and k not in FILLER and k not in STOPWORDS and k not in seen:
                seen.add(k)
                words.append(w.strip(".,!?؟،"))
    words = " ".join(words)[:200].split() + [b.strip() for b in budget]
    return " ".join(words)[:300] or " ".join(texts)[:300]


async def run_rules(raw: str, note: str) -> dict:
    """No model could plan the search. With a web-search key: the normal web search for the shopper's own words
    (search engines understand them), with a shorter judge; if no model judges either, the word rules pick. Without
    one: the built-in store searches with simple word rules."""
    if websearch.available():
        q = plain_request([_without_budget(raw)])  # a budget ("في حدود 15 ألف") is not a word to search for
        # every model is resting for a while: the web search's pages couldn't be judged either (live 2026-11-25:
        # 50-80 s, then nothing). Answer in seconds from our own price list instead, each price checked on its page
        wait = None
        if NO_LLM.get() or llm.available() and ((wait := await llm.free_in()) is None or wait > OUTAGE_WAIT):
            return await _outage_answer(raw, q, wait, note)
        # no model could plan it, though some aren't resting: they're failing or slow now (live 2026-11-25: 141 s,
        # then nothing). The quick answer first; the slow search only when it found nothing
        quick = await _outage_answer(raw, q, wait, note)
        if quick["results"] or quick.get("ask"):
            return quick
        lo, hi, _ = budget_in(raw)
        out = await run(q, plan={"action": "search", "request": q, "queries": [q], "web_queries": [q],
                                 "simple": True, "judge_budget": 20, "min_price": lo, "max_price": hi},
                        budget_text=raw)
        out["understood"] = note
        out["mode"] = "rules"
        return out
    q: ParsedQuery = parse_query(raw)
    products, errors = await _search_all([q.search_text])
    picks, unchecked, _ = await checked_only(rank(products, q))
    return {
        "mode": "rules", "source": "stores",
        "understood": note,
        "request": raw,
        "suggested_products": [],
        "queries": [q.search_text],
        "requirements": q.must_have,
        "max_price": q.max_price, "min_price": q.min_price,
        "summary": "",
        "candidates_checked": len(products),
        "results": [p.to_dict() for p in picks],
        "unchecked": unchecked,
        "store_errors": errors,
    }


# our own live check (scripts/live_site.py with the CRON_SECRET header and x-no-llm) answers as if every model rested
NO_LLM: contextvars.ContextVar[bool] = contextvars.ContextVar("no_llm", default=False)
OUTAGE_WAIT = 15  # seconds: a model free again within this is worth the normal search (a call waits for it); later, the quick answer
OUTAGE_MAX = 12  # offers of our price list checked on their pages when no model can help
_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def _fold(text: str) -> str:
    """Arabic spelling variants made one (أ/ا, ة/ه, ى/ي) and lower case, for matching words."""
    return _DIACRITICS.sub("", (text or "").lower().translate(_AR_FOLD))


def _stem(word: str) -> str:
    """The part of an Arabic word its forms share ("السماعات" / "سماعة" -> "سماع"), so a title's keywords match."""
    w = _fold(word)
    if re.search(r"[\u0600-\u06ff]", w):
        w = w[2:] if w.startswith("ال") and len(w) > 4 else w
        for end in ("ات", "ه", "ين"):
            if w.endswith(end) and len(w) - len(end) >= 3:
                w = w[:-len(end)]
                break
    return w


def _has_word(hay: str, word: str) -> bool:
    """A number the shopper wrote is a whole number in the title ("16" is not in the TV code "FJ16EX"; "16 قدم" or
    "16ft" is); any other word may be part of a longer one (Arabic stems, "galaxy" in "galaxy-a15")."""
    if word.isdigit():
        return bool(re.search(rf"(?<![a-z0-9.]){word}(?![0-9.])", hay))
    return word in hay


def _without_budget(text: str) -> str:
    """The request without its budget ("في حدود 15 ألف"): a price is not a product word to search or match."""
    return without_budget(text)


def _shelf_offers(raw: str, request: str, exact: bool = True) -> list[Product]:
    """No model can understand the request: our price list's products whose title or keywords (English and Arabic,
    from the indexing step) have most of the shopper's words, cheapest first. A model number they wrote must be
    there (exact=False: it may not, for the same brand's other models offered as alternatives). Each is still
    checked on its own page before it's shown."""
    from .query import STOPWORDS, AR_VOCAB
    lo, hi, _ = budget_in(raw)
    # each word of the request, with its English word when we know one ("سماعات" -> "earbuds")
    text = phrased(_without_budget(request))  # "سماعة جي بي ال": the brand is one word, "jbl"
    groups: list[set[str]] = []
    for w in text.split():
        w = w.strip(".,!?؟،()").lower()
        if not w or w in STOPWORDS or w in _SEARCH_NOISE or w in FILLER or (len(w) < 3 and not any(c.isdigit() for c in w)):
            continue
        if w.isdigit() and len(w) >= 4:  # "2000" with no unit is mostly a price, not a product word
            continue
        if describes(w):  # "كاميرته حلوة": what it should be like, which no title says and no rule can check
            continue
        alts = {_stem(w)} | ({AR_VOCAB[w]} if w in AR_VOCAB else set()) | ({AR_WORDS[w]} if w in AR_WORDS else set())
        # the other ways titles write it: a brand's spellings ("l'oreal"), a kind's words ("برفان" -> "eau de parfum")
        alts |= {_fold(a) for e in list(alts) for a in BRAND_ALIASES.get(e, ()) + tuple(kind_synonyms(e))}
        if alts not in groups:
            groups.append(alts)
    # a size ("14 قدم", "10 كيلو") is checked by why_not (a title may not say it): not one of the words most of which
    # a title must have, or a fridge titled in liters never reaches that check
    sizes = wanted_sizes(english_words(_without_budget(request)))
    size_words = {n for n, _ in sizes} | {u for _, u in sizes}
    groups = [g for g in groups if not g & size_words and not (g & set(AR_WORDS) and {AR_WORDS.get(a) for a in g} & size_words)] \
        if size_words else groups
    if not groups:
        return []
    codes = [next(iter(g)) for g in groups if re.search(r"[a-z]", next(iter(g))) and re.search(r"\d", next(iter(g)))]
    ranked: list[set[str]] = []  # (exact=False) words that put the nearest models first, none of them needed
    if not exact:
        if not codes and not named_model(english_words(_without_budget(request))):
            return []
        codes = []
        # the same brand's other models: its number and its variant words ("12", "pro", "plus") may differ, they
        # only rank the nearest ones first (a "12 Pro+" request: the 13 Pro+ and 15 Pro before the C75)
        core = [g for g in groups if not any(re.search(r"\d", a) or a in VARIANTS for a in g)]
        ranked = [g for g in groups if g not in core and not any(re.search(r"\d", a) for a in g)]
        groups = core or groups
    words = sorted({a for g in groups for a in g}, key=lambda w: (not any(c.isdigit() for c in w), -len(w)))
    now = time.time()
    rows = _db_safe(db.catalog_like, words[:8], market.current().code, now - catalog.FRESH_HOURS * 3600, 300,
                    now - catalog.FOUND_DAYS * 86400, (), lo, hi) or []
    need = max(1, -(-len(groups) * 6 // 10))  # most of the words (60%, rounded up)
    kinds = kinds_in(english_words(request))
    scored = []
    for r in rows:
        if not same_kind(r.get("title") or "", kinds):
            continue  # a "Sharp fridge" request never fills its places with Sharp TVs
        hay = _fold(" ".join(str(r.get(k) or "") for k in ("title", "keywords", "attrs")))
        hits = sum(any(_has_word(hay, a) for a in g) for g in groups)
        if hits < need or any(c not in _squash_size(hay) for c in map(_squash_size, codes)):
            continue
        hits += sum(any(_has_word(hay, a) for a in g) for g in ranked)
        price = r.get("price")
        if not isinstance(price, (int, float)) or price <= 0:
            continue
        if (hi and price > hi) or (lo and price < lo):
            continue
        try:
            accessory = bool(json.loads(r.get("attrs") or "{}").get("accessory"))
        except (ValueError, AttributeError):
            accessory = False
        p = Product(store=r["store"], title=r["title"], price=price, url=r["url"], image=r["image"] or None,
                    old_price=r["old_price"])
        if r.get("trust") is None and r.get("category") != db.FOUND:
            p.trusted, p.trust_score, p.trust_signals = True, 100, ["متجر مشهور"]
        else:
            p.trusted, p.trust_score = trust.is_known(r["url"]), r.get("trust")
            if not p.trusted and (p.trust_score or 0) < MIN_TRUST:
                continue
        scored.append((accessory, -hits, price, p))
    if exact:  # the small stores' full lists too (app/shelf.py)
        scored += [(False, -len(groups), p.price, p) for p in shelf.find(_shelf_text(request), minp=lo, maxp=hi)[:SHELF_FINDS]]
    if not wants_accessory(english_words(request)):  # a phone's cases and screen guards share its words
        scored = [x for x in scored if not x[0] and not is_accessory(x[3].title)]
    scored.sort(key=lambda x: (x[1], x[2]))
    picked, by_store = [], {}
    for _, _, _, p in scored:
        if p.url not in {q.url for q in picked} and by_store.get(p.store, 0) < 4:
            by_store[p.store] = by_store.get(p.store, 0) + 1
            picked.append(p)
        if len(picked) >= OUTAGE_MAX:
            break
    return sorted(picked, key=_paid)


def _matches_request(p: Product, eng: str) -> bool:
    """With no model to judge it, an offer must at least be the brand, the kind of product and the size the shopper
    wrote: a Samsung 55-inch TV request never shows a 32-inch monitor or a 43-inch TV, a Toshiba 10 kg washer never a
    Fresh 6 kg one, a Sharp fridge never a Sharp TV. The brand may be written in English or Arabic in the title."""
    return _why_not(p, eng) is None


def _why_not(p: Product, eng: str) -> str | None:
    """Why the offer isn't what the request (english_words output) asks for, or None when it is (query.why_not)."""
    return why_not(p.title, eng)


async def _nothing() -> tuple[list, dict]:
    return [], {}


def _is_part(title: str) -> bool:
    """An accessory or a part (a case "compatible with" the phone, a laptop stand), not the product itself."""
    return is_accessory(title)


def _fitting(products: list[Product], eng: str) -> list[Product]:
    """The store search's products that are what the shopper wrote (no model to judge them): most of the request's
    words in the title (60%), or every model number they wrote when there is one (a word with letters and digits,
    e.g. r50i: Arabic titles have little else in English), cheapest first. Accessories that share a phone's words
    (a case "compatible with" it) are left out unless the shopper asked for one, and so are those under a quarter of
    the middle price of the fitting products."""
    # who it's for is checked on its own (_why_not): "men" is inside "women"
    sizes = wanted_sizes(eng)  # a size is checked by why_not: a title may not say it (a fridge in liters, not feet)
    size_words = {n for n, _ in sizes} | {u for _, u in sizes}
    words = [_squash_size(w) for w in eng.split() if _squash_size(w) and w not in ("men", "women")
             and w not in size_words]
    if not words:
        return []
    synonyms = {w: {x for x in map(_squash_size, kind_synonyms(w)) if len(x) >= 4 or x in ("edp", "edt")}
                for w in words}  # "perfume": "edp", "eaudeparfum"...
    codes = [w for w in words if re.search(r"[a-z]", w) and re.search(r"\d", w)]
    # a model's own number (r50i, a55, 15irh10) names the product; a size or a chip (512gb, i5) doesn't
    names = [c for c in codes if len(c) >= 4 and not re.fullmatch(r"\d+(gb|tb|inch|kg|hp|mah|w|liter)", c)]
    need = max(1, -(-len(words) * 6 // 10))
    want_part = wants_accessory(eng)
    out = []
    for p in products:
        title = _squash_size(p.title)
        if not want_part and _is_part(p.title):
            continue
        if all(c in title for c in codes) and (names or sum(w in title or any(x in title for x in synonyms[w])
                                                            for w in words) >= need):
            out.append(p)
    if len(out) >= 3:
        mid = sorted(_paid(p) for p in out)[len(out) // 2]
        out = [p for p in out if _paid(p) >= mid / 4]
    return sorted(out, key=_paid)


# what a word says the product should be like, not what it is: no store title has it ("حلوة", "كويس") and no
# rule can check it ("كاميرته", "بطاريتها": a part of the product the shopper wants good)
_DESCRIBING = {_fold(w) for w in (
    "حلو", "حلوة", "حلوين", "كويس", "كويسة", "كويسين", "ممتاز", "ممتازة", "جامد", "جامدة", "قوي", "قوية", "جميل",
    "جميلة", "شيك", "كبير", "كبيرة", "صغير", "صغيرة", "خفيف", "خفيفة", "عالي", "عالية", "عالى",
    "مناسب", "مناسبة", "معقول", "معقولة", "اقتصادي", "اقتصادية", "رخيص", "رخيصة", "مضمون", "مضمونة", "افضل", "أفضل",
    "احسن", "أحسن", "اقوى", "أقوى", "اجمد", "أجمد", "جدا", "جداً", "اوي", "قوى", "خالص", "nice", "good", "great",
    "strong", "big")}


def describes(word: str) -> bool:
    """The word says how the product should be ("حلوة", "كويس") or names a part of it the shopper wants good
    ("كاميرته", "بطاريتها", "شاشتها"): words no title has, so the no-model match doesn't need them."""
    w = _fold(word)
    return (w in _DESCRIBING or bool(re.fullmatch(r"[\u0600-\u06ff]{3,}(?:ته|تها|تهم)", w))
            or _purpose(w))


# who a product is for, which titles do say ("kids", "men"): never just a use
_FOR_WHOM = {_fold(w) for w in ("اطفال", "أطفال", "رجاله", "رجالة", "رجال", "ولاد", "اولاد", "أولاد", "بيبي", "شباب",
                                  "ستات", "بنات", "حريمي", "صغيرين", "كبار")}


def _purpose(w: str) -> bool:
    """"للمذاكرة", "للشغل", "للجامعة": what the shopper will use it for, which store titles don't say (live 2026-12-10:
    "لابتوب للمذاكرة تحت 20 ألف" needed "مذاكرة" in a laptop's title, so with no model the price list gave 0). Not a
    use our words know in English ("للالعاب" -> gaming, "للبشرة" -> skin) or who it is for ("للأطفال")."""
    if not re.fullmatch(r"لل[\u0600-\u06ff]{3,}", w) or w[2:] in _FOR_WHOM:
        return False
    from .query import english_words
    return not english_words(w).strip()


# a price that fell a little under the shopper's range since our list read it is kept (good news); one far under it
# is another class of product, never what they asked for (live 2026-12-19: 100 EGP wired earphones for 1000-2000)
UNDER_SLACK = 0.85
# a floor the shopper stated ("من 20 لـ 40 ألف") is theirs, not a band we made round an amount: only a price that
# moved a little since our list read it stays under it (live 2026-12-23: a 17,777 phone for "من 20 لـ 40 ألف")
FLOOR_SLACK = 0.95


def _keep_budget(picks: list[Product], lo, hi) -> tuple[list[Product], list[str]]:
    """The last word on the budget, with each offer's price as its page showed it just now (a price moves between
    our list or the search and the check: live 2026-12-02, 1,499 became 1,545 and was shown for "تحت 1500"). Over the
    top of the range: left out, and named in the answer. In range but over the amount of "في حدود X": kept and marked
    "a bit over your budget". A little cheaper than the range after the check: kept (a price that fell is good news);
    far under it (UNDER_SLACK of a band we made, FLOOR_SLACK of a floor the shopper stated): left out.
    Returns (kept, names of the ones left out)."""
    hi, lo = _amount(hi), _amount(lo)
    said = around_amount(lo, hi)
    kept, over = [], []
    for p in picks:
        if hi is not None and _paid(p) > hi:
            over.append(p.title[:60])
            continue
        if lo is not None and _paid(p) < lo * (UNDER_SLACK if said else FLOOR_SLACK) and not any(
                _paid(q) >= lo and _paid(p) >= CHEAPER_SANE * _paid(q) and _memory(p.title) == _memory(q.title) != ""
                and _same_device(p.title, q.title) for q in picks):  # (the very phone in range, cheaper at this store)
            continue  # far under the range: another class of product (100 EGP wired earphones for 1000-2000)
        p.above_budget = said if said and _paid(p) > said else None
        kept.append(p)
    return kept, over


def _budget_line(picks: list[Product]) -> str:
    """One line on the offers marked "a bit over your budget", so the list doesn't read as all inside it."""
    said = next((p.above_budget for p in picks if p.above_budget), None)
    if not said:
        return ""
    n = sum(1 for p in picks if p.above_budget)
    return (f" {'واحد منهم' if n == 1 else f'{n} منهم'} سعره فوق الـ {said:,.0f} ج.م بحاجة بسيطة، ومتعلم عليه "
            f"\"أغلى شوية من ميزانيتك\".")


def _budget_text(lo: float | None, hi: float | None) -> str:
    """The budget in the shopper's words, for the answer: "من 10,500 لـ 17,250 ج.م"."""
    if lo and hi:
        return f"من {lo:,.0f} لـ {hi:,.0f} ج.م"
    if hi:
        return f"لحد {hi:,.0f} ج.م"
    return f"من {lo:,.0f} ج.م وطالع" if lo else ""


# "أحسن موبايل من 20 لـ 40 ألف", "افضل لابتوب للجرافيك", "best earbuds under 3000": the best of a kind, not one model
# named. Never "أحسن سعر"/"best price" (that IS the cheapest offer of what they named).
_BEST = re.compile(r"(?:^|\s|[،,.؟?!])(?:ال|و)?(?:احسن|افضل|اقوي|اجمد|احلي)(?!\s+(?:سعر|اسعار|عرض|عروض|خصم|"
                   r"تخفيض|مكان|متجر|موقع))(?=\s|$|[،,.؟?!])"
                   r"|\b(?:best|top|strongest)\b(?!\s+(?:price|prices|deal|deals|offer|offers|store|shop)\b)", re.I)
# the order a "best of a kind" request wants: what that money buys at its strongest, never the cheapest that fits
BEST_PREF = ("the strongest, best-reviewed models this budget buys first (newer chip, better camera, screen, battery "
             "and build for the money); entry-level models of a lower class than the budget last")


def wants_best(text: str) -> bool:
    """The shopper asks for the best of a kind ("أحسن موبايل في حدود 30 ألف"), not the best price of a product."""
    return bool(_BEST.search(_fold(text or "")))


def _best_request(plan: dict, last: str) -> None:
    """"أحسن موبايل من 20 لـ 40 ألف" is a request for the strongest models that money buys, compared, never "the
    cheapest phone between 20 and 40" (mahdy, 2026-12-23: the answer led with a 17,777 phone, a Galaxy A17 first and
    "أحسن" gone from the request). The request keeps "أحسن" (the judge reads it), the judge ranks the strongest first
    (a preference, so nothing is dropped for it), the list is the shopper's choice across models (need_based: best
    fit first) and the answer adds a comparison of the top ones (best_compare). One model named: left as it is."""
    if plan.get("action") not in ("search", "recommend") or not wants_best(last):
        return
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    if str(want.get("model") or "").strip() or plan.get("model_codes") and not plan.get("need_based"):
        return
    plan["need_based"] = plan["wants_best"] = True
    prefs = [x for x in plan.get("preferences") or [] if isinstance(x, str)]
    plan["preferences"] = [BEST_PREF] + [x for x in prefs if x != BEST_PREF]
    request = str(plan.get("request") or "").strip()
    if request and not wants_best(request):
        plan["request"] = f"أحسن {request}"
    need_queries(plan)  # each model the planner named is searched too (live 2026-12-23: only "سعر سامسونج A56" was,
    # and the answer was five A56 offers)


# the shopper asks for advice on what to get rather than naming it: "مش عارف اجيب ايه", "رشحلي", "هدية"...
_ADVICE = re.compile(r"مش\s+عارف|مش\s+عارفه|مش\s+متاكد|رشح|اقترح|انصح|ساعدني|اختارلي|اجيب\s+(?:ايه|اي)\b|"
                     r"(?:ايه|اي)\s+(?:احسن|افضل)|هدي[هة]|هدايا|\bgifts?\b|\brecommend|\bsuggest|\bideas?\b", re.I)


def open_request(text: str) -> bool:
    """With no model: the shopper asks what to get ("اختي فرحها قرب وعايز اجيبلها هديه"; "رشحلي اكسسوارات لبدلة")
    and names no product we can search for: no kind, brand or model number. Searching such words as they are brings
    whatever shares a word with them (live 2026-12-02: a 200 EGP necklace and a ring box for a sister's wedding gift),
    so the answer asks what they have in mind instead."""
    folded = _fold(_without_budget(text or ""))
    if not _ADVICE.search(folded):
        return False
    eng = english_words(_without_budget(text or ""))
    return not (kinds_in(eng) or _brands_in(text or "") or any(re.search(r"[a-z]", w) and re.search(r"\d", w)
                                                               for w in eng.split()))


OPEN_ASK = ("الموديلات الذكية مشغولة دلوقتي، وطلب زي ده محتاج أفهمه كويس عشان أجيبلك حاجة تناسبك فعلاً، مش أدوّر "
            "بالكلام زي ما هو وأجيبلك حاجات ملهاش علاقة. اكتبلي نوع الحاجة اللي في بالك (وماركتها وميزانيتك لو "
            "تعرفهم) وأنا أدورلك عليها دلوقتي، أو ابعت طلبك تاني {later} وأنا أفهمه وأرشحلك.")


_GIFT_WORDS = re.compile(r"هدي[هة]|هدايا|\bgifts?\b", re.I)
_FOR_HER = re.compile(r"ماما|مامتي|امي|والدتي|مراتي|زوجتي|اختي|خطيبتي|بنتي|صاحبتي|حبيبتي|عمتي|خالتي|جدتي|تيتا"
                      r"|\b(?:mom|mother|wife|sister|girlfriend|daughter)\b", re.I)
_FOR_HIM = re.compile(r"بابا|ابويا|والدي|جوزي|زوجي|اخويا|خطيبي|ابني|صاحبي|عمي|خالي|جدي"
                      r"|\b(?:dad|father|husband|brother|boyfriend|son)\b", re.I)
GIFT_IDEAS = {  # what's commonly given, as our price list and the stores' search can find it with no model
    "her": [("برفان حريمي", "women perfume"), ("شنطة يد حريمي", "women handbag"), ("ساعة حريمي", "women watch")],
    "him": [("برفان رجالي", "men perfume"), ("ساعة رجالي", "men watch"), ("ماكينة حلاقة", "men shaver")],
    "": [("برفان", "perfume"), ("ساعة سمارت", "smart watch"), ("سماعة بلوتوث", "bluetooth earbuds")],
}
GIFT_EACH = 4


async def _outage_gift_ideas(raw: str, wait: float | None, note: str) -> dict | None:
    """Every model resting and the shopper asks for a gift ("عايز هدية لماما في حدود 1000 جنيه"): instead of only
    "the models are busy" (live 2026-12-24 16:10 Cairo, while the same request gave 8 offers minutes later), the
    gifts people commonly give someone like that (perfume, a bag, a watch...), each searched like any request with
    no model, in their budget, checked on the store page, marked "check it suits". None when it isn't a gift or none
    of the ideas found a checked offer (the shopper is then asked what they have in mind)."""
    folded = _fold(raw or "")
    if not _GIFT_WORDS.search(folded):
        return None
    who = "her" if _FOR_HER.search(folded) else "him" if _FOR_HIM.search(folded) else ""
    _, _, said = budget_in(raw)
    ideas = GIFT_IDEAS[who]
    got = await asyncio.gather(*(_outage_answer(f"{ar} {said[0]}" if said else ar, en, wait, note) for ar, en in ideas),
                               return_exceptions=True)
    lists = [g.get("results") or [] for g in got if isinstance(g, dict)]
    lists = [[r for r in rows if not r.get("alternative")][:GIFT_EACH] for rows in lists]
    rows = [r for group in zip_longest(*lists) for r in group if r]  # the ideas take turns on the list
    if not rows:
        return None
    base = next(g for g in got if isinstance(g, dict))
    lo, hi = base.get("min_price"), base.get("max_price")
    budget = _budget_text(lo, hi)
    names = "، ".join(ar for (ar, _), rows_of in zip(ideas, lists) if rows_of)
    for r in rows:
        r["note"] = r.get("note") or GIFT_IDEA_NOTE
    log.info("agent: every model resting, a gift asked: %d checked offers of %s", len(rows), names)
    return {**base, "understood": GIFT_UNDERSTOOD, "request": raw, "queries": [en for _, en in ideas], "results": rows,
            "over_budget": [], "compare": None,
            "summary": (f"الموديلات الذكية مشغولة دلوقتي، فدي أفكار هدايا {budget + ' ' if budget else ''}بيجيبها ناس "
                        f"كتير ({names})، من فهرس الأسعار بتاعنا واتأكدنا من سعرها من صفحة المتجر دلوقتي حالاً. "
                        f"جرب تاني {_wait_text(wait)} وأنا أفهم طلبك كويس وأرشحلك حاجة مناسبة بالظبط.")}


GIFT_UNDERSTOOD = "الموديلات الذكية مشغولة دلوقتي، فدورتلك على أفكار هدايا معروفة في ميزانيتك."
GIFT_IDEA_NOTE = "فكرة هدية من غير مراجعة الموديلات الذكية: اتأكد إنها تناسب"


def _wait_text(wait: float | None) -> str:
    if wait is None or wait > 3 * 3600:
        return "بعد شوية"
    mins = max(1, round(wait / 60))
    return "كمان دقيقة" if mins == 1 else f"كمان {mins} دقايق" if mins <= 10 else f"كمان {mins} دقيقة"


WHO_WORDS = {"men", "women", "kids", "boy", "boys", "girl", "girls"}
_ONLY_FOR_WHO = re.compile(r"(?:men|women|kids|boys?|girls?|x{0,3}[sl]|m|xs|xxl|xxxl|\d+xl|\d+(?:\.\d+)?)")


def _names_product(eng: str, raw: str) -> bool:
    """The request's English words name something to search for: a kind, a brand, a model or any word that isn't
    just who it's for or a size."""
    return bool(kinds_in(eng) or _brands_in(raw) or any(not _ONLY_FOR_WHO.fullmatch(w) for w in eng.split()))


async def _outage_answer(raw: str, request: str, wait: float | None, note: str) -> dict:
    """Every free model is resting: an answer in seconds, not a minute of searching that ends empty. Our price list's
    offers for the shopper's words, each opened on its store page just now and shown only if that page shows the
    price (no model guesses anything), marked "check the model" since no model compared them to the request; with
    none, an honest message and today's deals."""
    t0 = time.monotonic()
    if open_request(raw) and (gift := await _outage_gift_ideas(raw, wait, note)):
        return gift
    if open_request(raw):  # what to get is the question: no model can answer it, word matches would only mislead
        log.info("agent: every model resting and %r names no product: asking what they have in mind", raw[:80])
        return {"mode": "rules", "source": "catalog", "outage": True, "ask": OPEN_ASK.format(later=_wait_text(wait)),
                "understood": note, "request": raw, "suggested_products": [], "queries": [], "requirements": [],
                "max_price": None, "min_price": None, "summary": "", "candidates_checked": 0, "results": [],
                "unchecked": [], "store_errors": {}, "no_llm_funnel": {"open_request": True}}
    _progress("الموديلات الذكية مشغولة دلوقتي، فبدورلك في فهرس الأسعار بتاعنا وبتأكد من كل سعر من صفحة المتجر...")
    lo, hi, said = budget_in(raw)  # the budget as the shopper wrote it ("في حدود 15 ألف": about 10,500-17,250)
    if not said:
        lo, hi, said = budget_in(request)
    plain = without_box(request)  # "55 x 40 x 23": no title says it, so each offer's note says to check it
    boxed = plain != " ".join(request.split())
    asked = (without_box(raw), plain) if boxed else (raw, request)
    eng = english_words(_without_budget(plain if boxed else request))
    if not _names_product(eng, raw):
        # only who it's for and a size are left in English ("بنطلون جينز رجالي مقاس XL" -> "men xl"): the stores'
        # search for those words brings anything (live 2026-12-09: HP laptop batteries "SR04XL" for jeans in XL)
        log.info("agent: no product word in %r (%r): no store search with no model", raw[:80], eng)
        eng = ""
    # clothes and shoes: "36", "XL", "43" is the size, which no title of the stores' search says, not a model number
    # (live 2026-12-09: jeans in 36 shown as "other models of the same brand"). Matched without it; each offer says
    # to check the size on its page (no model reads the page for it)
    eng, wear_size = _without_wear_size(eng)
    side = longest_side(request)  # "55 x 40 x 23": the stores are asked for "55 cm", and no 80 cm one is shown
    fits = lambda p: (not (hi and _paid(p) > hi) and not (lo and _paid(p) < lo)
                      and not (side and longer_than(p.title, side)))
    # our price list, and the big stores' own search pages for the request in English words (no model needed)
    shelf, (found, errors) = await asyncio.gather(asyncio.to_thread(_shelf_offers, *asked),
                                                  _store_search([f"{eng} {side:g} cm" if side else eng]) if eng else _nothing())
    shelf = [p for p in shelf if not (side and longer_than(p.title, side))]
    have = {p.url for p in shelf}
    fitting = [p for p in _fitting(found, eng) if p.url not in have and fits(p)]
    pool, _ = _heard_first(_without_cheap_parts(shelf + fitting[:OUTAGE_MAX]), request,
                           lambda p: _why_not(p, eng) in (None, "size?"))
    why = {p.url: _why_not(p, eng) for p in pool}
    picks = [p for p in pool if why[p.url] is None]
    if len(picks) < NEAR_SIZE_UNDER:
        # live 2026-12-02: "ثلاجة توشيبا 14 قدم" showed one vague page, and left out six real Toshiba fridges whose
        # titles give liters, not feet. The brand and kind they asked for, with a size the title doesn't say, come
        # after the exact ones, marked as close to the request ("check the size")
        picks += [_mark_unsure_size(p) for p in pool if why[p.url] == "size?" and fits(p)][:OUTAGE_MAX - len(picks)]
    if not picks:  # not the model they named anywhere: the same model in another storage, then the same brand's
        # other models, marked as alternatives
        near = pool + [p for p in await asyncio.to_thread(_shelf_offers, *asked, False) if p.url not in have]
        if lettered_model(eng.split()):  # (an old iPhone's nearest choices: the cheapest iPhones, not this year's "Max")
            near = sorted({p.url: p for p in near + await asyncio.to_thread(_shelf_offers, "iphone", "iphone", False)
                           }.values(), key=_paid)
        picks = [_mark_other_size(p, got, eng) for p in near if fits(p) and (got := _storage_alternative(p.title, eng))]
        picks += [_mark_other_model(p) for p in near if not p.other_size and other_variant(p.title, eng) and fits(p)
                  and why_not(p.title, eng, model=False) is None][:OUTAGE_MAX - len(picks)]
    # "أحسن موبايل من 20 لـ 40 ألف": the strongest class of our price pages in the budget, compared, not the first word
    # matches; no model is needed for it (best_compare orders by class then)
    best = wants_best(raw) and bool(lo or hi) and not named_model(eng)
    if best:
        picks = []
    shown, unchecked, gone = await checked_only(picks, quick=True) if picks else ([], [], 0)
    # the price on its page just now, not the one in our list, must be in the budget
    shown, over = _keep_budget([p for p in shown if not (lo and _paid(p) < lo)], lo, hi)
    for p in shown:
        p.unconfirmed = True  # no model compared them to the request: "check the model"
        if (wear_size or boxed) and not p.alternative:
            p.note = UNSURE_SIZE_NOTE
    # a budget and no exact model: our checked price pages in the budget too, so the answer is never empty or thin
    on_pages: list[Product] = []
    if len(shown) < MIN_RESULTS and (lo or hi):
        words = eng.split()
        model = next((w for w in words if re.search(r"[a-z]", w) and re.search(r"\d", w)
                      and not re.fullmatch(r"\d+(gb|tb|inch|kg|hp|mah|w|liter|ml)", w)), None)
        want = {"kind": " ".join(sorted(kinds_in(eng))), "brand": next((w for w in words if w in BRANDS), None),
                "model": model}
        have_urls = {p.url for p in shown}
        on_pages = [p for p in await asyncio.to_thread(budget_shelf, {"product": want, "need_based": True,
                                                                      "wants_best": best}, raw, lo, hi) if p.url not in have_urls][:SHELF_MAX - len(shown)]
        shown = _keep_budget(shown + on_pages, lo, hi)[0]
    if len(shown) < MIN_RESULTS and eng:
        # still thin (no budget, or the budget's pages gave few): our price pages of the very thing they wrote,
        # checked on their store pages in the last few hours, so a store page that doesn't open now (Amazon at night)
        # or a model missing from today's price list doesn't leave the answer with one or two offers
        have_urls = {p.url for p in shown}
        more = [p for p in await asyncio.to_thread(pages_matching, eng, lo, hi) if p.url not in have_urls]
        more = more[:max(0, SHELF_MAX - len(on_pages))][:max(0, OUTAGE_MAX - len(shown))]
        for p in more:
            p.unconfirmed = True  # no model compared them to the request either: "check the model"
        on_pages += more
        shown += more
    compare = None
    if best and len(shown) >= 2:
        plan = {"request": raw, "need_based": True, "wants_best": True}
        try:
            cheaper, twins = await _cheapest_of_models(shown, found, lo)
            shown = _keep_budget(shown + cheaper, lo, hi)[0]
            compare = await best_compare(shown, plan, twins)
        except Exception as e:  # never costs the answer
            log.warning("agent: comparison with no model: %s: %s", type(e).__name__, e)
    # how many offers each step kept, for the live check: where a request with no model ends with too few
    funnel = {"understood": eng, "price_list": len(shelf), "store_search": len(found), "store_fitting": len(fitting),
              "matched": len(picks), "checked": len(shown), "sold_out": gone, "budget": [lo, hi],
              "out_of_budget": len(over), "price_pages": len(on_pages),
              "left_out": [f"{why[p.url]}: {p.title[:60]}" for p in pool if why[p.url]][:6]}
    later = _wait_text(wait)
    budget = _budget_text(lo, hi)
    wishes = [w for w in _without_budget(raw).split() if describes(w.strip(".,!?؟،()"))
              and not (compare and wants_best(w))]
    if shown and all(p.other_model or p.other_size for p in shown):
        what = ("نفس الموديل بسعة تانية" if all(p.other_size for p in shown) else "موديلات تانية من نفس الماركة"
                if not any(p.other_size for p in shown) else "نفس الموديل بسعة تانية وموديلات قريبة")
        summary = (f"الموديلات الذكية مشغولة دلوقتي. مفيش تطابق مؤكد {'للسعة اللي طلبتها' if any(p.other_size for p in shown) else 'للموديل ده'} "
                   f"في فهرس الأسعار بتاعنا، فدي أقرب بدائل {budget + ' ' if budget else ''}ليه ({what}) متعلم عليها "
                   f"إنها بدائل، واتأكدنا من سعرها من صفحة المتجر دلوقتي حالاً. جرب تاني {later} لبحث أدق في كل المتاجر.")
    elif shown:
        summary = (f"الموديلات الذكية مشغولة دلوقتي، فدي عروض {budget + ' ' if budget else ''}من فهرس الأسعار بتاعنا "
                   f"اتأكدنا من سعرها من صفحة المتجر دلوقتي حالاً، بس اتأكد إن الموديل هو اللي عايزه.")
        if compare:
            summary = (f"الموديلات الذكية مشغولة دلوقتي، فدي أعلى فئة {budget + ' ' if budget else ''}من صفحات الأسعار "
                       f"بتاعتنا، من الأعلى فئة للأقل، ومواصفاتهم جنب بعض تحت.")
        if any(p.alternative and not p.other_model for p in shown):
            summary += " اللي عليها \"بديل\" نفس الماركة والنوع بس المقاس مش مكتوب في اسمها، فاتأكد منه."
        if wishes:  # "كاميرته حلوة": no rule can compare that, only a model
            summary += f" مقدرتش أقارن \"{' '.join(wishes)}\" من غير الموديلات الذكية."
        if on_pages:
            summary += " " + _shelf_note(len(on_pages), lo, hi)
        summary += f" جرب تاني {later} لبحث أدق في كل المتاجر."
    else:
        summary = (f"الموديلات الذكية مشغولة دلوقتي ومقدرتش ألاقي عروض {budget + ' ' if budget else ''}اتأكدنا من "
                   f"سعرها. جرب تاني {later}، ولحد ساعتها شوف عروض النهارده اللي اتأكدنا من أسعارها.")
    _label_other_models(shown, raw)
    shown, perfume_note = _perfume_line_up(shown, raw)
    summary += perfume_note
    TIMES.clear()
    TIMES["outage"] = round(time.monotonic() - t0, 1)
    log.info("agent: every model resting (free in %s s): %d of %d offers from our price list checked in %.1fs",
             None if wait is None else round(wait), len(shown), len(picks), time.monotonic() - t0)
    return {
        "mode": "rules", "source": "catalog", "outage": True, "deals_link": True, "timings": dict(TIMES),
        "understood": note, "request": raw, "suggested_products": [], "queries": [request], "requirements": [],
        "max_price": hi, "min_price": lo, "summary": summary + _budget_line(shown), "over_budget": over[:4],
        "candidates_checked": len(picks),
        "sold_out_dropped": gone, "results": [p.to_dict() for p in _ordered(shown, "")], "unchecked": unchecked,
        "store_errors": errors or {}, "no_llm_funnel": funnel, "compare": compare,
    }


def _probe_options(html: str) -> dict:
    """What a page says about its options, for the store pages check: the choice menu we read (_mark_choices), the
    options data (extract.variant_stock), and short pieces of the page around its size/stock markup."""
    _, choices = _mark_choices(html)
    marks = []
    for key in ("size_name", "dimensionValuesDisplayData", "dimensionToAsinMap", "inline-twister", "swatch",
                "dropdownUnavailable", "dropdownAvailable", "asinVariationValues", "variationValues"):
        if (at := html.find(key)) >= 0:
            marks.append({"key": key, "count": html.count(key), "around": html[max(0, at - 150):at + 350]})
    return {"choices": choices[:600], "variants": extract_mod.variant_stock(html)[:15], "marks": marks}


def _probe_read(url: str, r: httpx.Response, wanted: str) -> dict:
    """What probe_pages tells about one answer of a page (CPU work: run in a worker thread)."""
    page = r.text[:MAX_PAGE_CHARS]
    robot = _is_robot_check(page)
    out = {"status": r.status_code, "bytes": len(r.content), "robot_check": robot,
           "products": len(extract_products(page, trust.store_name(url), str(r.url))),
           "title": extract_mod.page_title(page)[:100] if r.status_code == 200 else ""}
    if r.status_code == 200 and not robot:  # how the page shows its sizes/colors
        out["options"] = _probe_options(page)
        # what a result check's LLM read gets from this page (`wanted`: the size/color asked for), and the
        # prices of its own product data: shows why a read found no price
        html = _trim_page(page)
        title = extract_mod.page_title(html)
        text, _, _ = _main_price_text(url, html, title, wanted)
        out["read_text"] = text[:4000]
        out["data_prices"] = [(p.title[:60], p.price, p.in_stock) for p in
                              extract_products(html, trust.store_name(url), str(r.url))[:6]]
    return out


async def probe_pages(urls: list[str], wanted: str = "") -> dict:
    """For the store pages check (main.py /api/cron/page-probe): how each page answers this server, both ways we ask
    (browser-like and our crawler name) and through the reader service, plus what we remember about its site.
    Nothing is saved; robots.txt is read first and a disallowed page isn't requested."""
    async def timed(coro):
        t = time.monotonic()
        try:
            r = await asyncio.wait_for(coro, timeout=15)
            return r, round(time.monotonic() - t, 1)
        except Exception as e:
            return e, round(time.monotonic() - t, 1)

    async def one(client: httpx.AsyncClient, url: str) -> dict:
        row: dict = {"url": url}
        allowed, secs = await timed(fetchers.robots_allows(client, url))
        row["robots"] = {"allowed": allowed is True, "rule": fetchers.robots_reason(url), "seconds": secs}
        if allowed is not True:
            return row
        for name, headers in (("browser_like", HEADERS), ("crawler_name", catalog.BOT_HEADERS)):
            r, secs = await timed(client.get(url, headers=headers, follow_redirects=True, timeout=15))
            if isinstance(r, Exception):
                row[name] = {"error": type(r).__name__, "seconds": secs}
                continue
            # every read of the page in a worker thread: a big home page read on the event loop held the server
            # past Render's 5 s health check (live 2026-12-22, a new store's pages checked)
            row[name] = await asyncio.to_thread(_probe_read, url, r, wanted)
            row[name]["seconds"] = secs
        r, secs = await timed(fetchers._jina_response(client, url))
        row["reader"] = ({"error": type(r).__name__, "seconds": secs} if isinstance(r, Exception)
                         else {"status": r.status_code, "chars": len(r.text), "seconds": secs, "start": r.text[:200]})
        if os.getenv("SCRAPINGANT_API_KEY"):  # the monthly-quota page reader: 1 credit of 10,000 a month
            got, secs = await timed(fetchers._scrapingant(client, [url]))
            row["scrapingant"] = ({"error": type(got).__name__, "seconds": secs} if isinstance(got, Exception)
                                  else {"chars": len(got.get(url, "")), "seconds": secs,
                                        "start": got.get(url, "")[:200]})
        row["remembered"] = dict(_host(url))
        return row

    async with netguard.guarded_client() as client:
        rows = await asyncio.gather(*(one(client, u) for u in urls))
    return {"pages": list(rows)}


async def probe_load(n: int = 12, together: bool = True) -> dict:
    """For the store pages check: open `n` recent Amazon and Jumia product pages from our price list the way a search
    does (all at once, or one by one), timing each one's download, text decoding and reading, and how late the
    server's event loop ran meanwhile (a slow free CPU shows as lag). Nothing is saved."""
    since = time.time() - 3 * 86400
    rows = await asyncio.to_thread(_db_safe, db.catalog_since, market.current().code, since)
    by_store: dict[str, list[str]] = {}
    for r in rows or []:
        u = r.get("url") or ""
        d = trust.domain(u)
        if d in ("amazon.eg", "jumia.com.eg") and _page_id(u):
            by_store.setdefault(d, []).append(u)
    urls = [u for pair in zip(*(v[-n:] for v in by_store.values())) for u in pair][:n]
    lag = [0.0]
    stop = asyncio.Event()

    async def watch():
        while not stop.is_set():
            t = time.monotonic()
            await asyncio.sleep(0.1)
            lag[0] = max(lag[0], time.monotonic() - t - 0.1)

    async def one(client, sem, url):
        row: dict = {"url": url}
        t0 = time.monotonic()
        try:
            async with sem:
                t1 = time.monotonic()
                r = await asyncio.wait_for(_get_page(client, url, _host(url), 30), timeout=30)
            row.update(wait=round(t1 - t0, 1), download=round(time.monotonic() - t1, 1), status=r.status_code,
                       bytes=len(r.content), charset_header="charset" in r.headers.get("content-type", "").lower())
            t2 = time.monotonic()
            await asyncio.to_thread(lambda: r.text)
            row["decode"] = round(time.monotonic() - t2, 2)
            t3 = time.monotonic()
            products, _ = await asyncio.to_thread(_parse_page, url, r)
            row.update(read=round(time.monotonic() - t3, 2), products=len(products))
        except Exception as e:
            row["error"] = type(e).__name__
        row["total"] = round(time.monotonic() - t0, 1)
        return row

    watcher = asyncio.create_task(watch())
    t = time.monotonic()
    async with netguard.guarded_client() as client:
        sem = asyncio.Semaphore(MAX_PAGES if together else 1)
        out = await asyncio.gather(*(one(client, sem, u) for u in urls))
    stop.set()
    await watcher
    return {"pages": list(out), "together": together, "seconds": round(time.monotonic() - t, 1),
            "max_loop_lag": round(lag[0], 2), "found": {d: len(v) for d, v in by_store.items()}}
