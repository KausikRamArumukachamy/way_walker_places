"""Check country place files: can people find the places they'd look for?

    python -I tools/places/check_packs.py <folder with *.db or *.db.gz>

For each country, tries searches people really type (airport codes, the
capital in English and in the local language) and prints what's missing,
plus how many places have English and other-language names.
"""
import gzip
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from waypack import tokens  # noqa: E402  (same word splitting as the app)

AIRPORT, RAIL, CITY_KINDS = {30}, {10, 11}, {1, 2}

# pack id -> [(search, kinds it should find or None, name should contain)]
CHECKS: dict[str, list[tuple[str, set[int] | None, str]]] = {
    "india": [("ndls", RAIL, "New Delhi"), ("del", AIRPORT, "Indira"),
              ("கோயம்பேடு", None, ""), ("नई दिल्ली", None, "")],
    "new-zealand": [("akl", AIRPORT, "Auckland"), ("auckland", CITY_KINDS, ""),
                    ("wellington", CITY_KINDS, "")],
    "australia": [("syd", AIRPORT, ""), ("sydney", CITY_KINDS, ""),
                  ("melbourne", CITY_KINDS, "")],
    "us": [("jfk", AIRPORT, ""), ("new york", CITY_KINDS, ""),
           ("chicago", CITY_KINDS, ""), ("penn station", RAIL, "")],
    "mexico": [("mex", AIRPORT, ""), ("guadalajara", CITY_KINDS, "")],
    "canada": [("yyz", AIRPORT, ""), ("montreal", CITY_KINDS, ""),
               ("toronto", CITY_KINDS, "")],
    "united-kingdom": [("lhr", AIRPORT, ""), ("heathrow", AIRPORT, ""),
                       ("london", CITY_KINDS, ""), ("caerdydd", CITY_KINDS, "")],
    "sri-lanka": [("cmb", AIRPORT, ""), ("colombo", CITY_KINDS, ""),
                  ("කොළඹ", None, "")],
    "nepal": [("ktm", AIRPORT, ""), ("kathmandu", CITY_KINDS, ""),
              ("काठमाडौं", None, "")],
    "united-arab-emirates": [("dxb", AIRPORT, ""), ("dubai", CITY_KINDS, ""),
                             ("دبي", None, ""), ("abu dhabi", None, "")],
    "qatar": [("doh", AIRPORT, ""), ("doha", CITY_KINDS, ""), ("الدوحة", None, "")],
    "oman": [("mct", AIRPORT, ""), ("muscat", None, "")],
    "bahrain": [("bah", AIRPORT, ""), ("manama", None, "")],
    "kuwait": [("kwi", AIRPORT, ""), ("kuwait", None, "")],
    "saudi-arabia": [("ruh", AIRPORT, ""), ("jed", AIRPORT, ""), ("riyadh", None, ""),
                     ("jeddah", None, ""), ("mecca", None, ""), ("الرياض", None, "")],
    "japan": [("shinjuku", None, ""), ("しんじゅく", None, ""), ("nrt", AIRPORT, ""), ("hnd", AIRPORT, ""), ("東京", None, ""),
              ("tokyo", None, ""), ("とうきょう", None, ""), ("osaka", None, "")],
    "china": [("上海", None, ""), ("pek", AIRPORT, ""), ("北京", None, ""), ("beijing", None, ""),
              ("shanghai", None, "")],
    "south-korea": [("부산", None, ""), ("icn", AIRPORT, ""), ("서울", None, ""), ("seoul", None, ""),
                    ("busan", None, "")],
    "taiwan": [("tpe", AIRPORT, ""), ("台北", None, ""), ("taipei", None, "")],
    "mongolia": [("ulaanbaatar", None, ""), ("улаанбаатар", None, "")],
    "thailand": [("phuket", None, ""), ("bkk", AIRPORT, ""), ("bangkok", None, ""),
                 ("กรุงเทพ", None, ""), ("chiang mai", None, "")],
    "vietnam": [("sgn", AIRPORT, ""), ("han", AIRPORT, ""),
                ("hanoi", None, ""), ("ha noi", None, ""),
                ("ho chi minh", None, ""), ("saigon", None, "")],
    "malaysia": [("kul", AIRPORT, ""), ("kuala lumpur", None, ""), ("penang", None, "")],
    "singapore": [("sin", AIRPORT, ""), ("changi", None, ""), ("orchard", None, "")],
    "brunei": [("bwn", AIRPORT, ""), ("bandar seri begawan", None, "")],
    "indonesia": [("cgk", AIRPORT, ""), ("jakarta", None, ""),
                  ("bali", None, ""), ("dps", AIRPORT, "")],
    "philippines": [("mnl", AIRPORT, ""), ("manila", None, ""),
                    ("cebu", None, "")],
    "germany": [("monaco di baviera", None, ""), ("koln", None, ""), ("cologne", None, ""), ("ミュンヘン", None, ""), ("fra", AIRPORT, ""), ("munchen", None, ""),
                ("munich", None, ""), ("berlin", None, "")],
    "france": [("parigi", None, ""), ("nizza", None, ""), ("marseille", None, ""), ("cdg", AIRPORT, ""), ("paris", None, ""),
               ("gare du nord", RAIL, "")],
    "italy": [("venedig", None, ""), ("venice", None, ""), ("florence", None, ""), ("firenze", None, ""), ("fco", AIRPORT, ""), ("roma", None, ""), ("rome", None, ""),
              ("milano", None, ""), ("milan", None, "")],
    "spain": [("sevilla", None, ""), ("seville", None, ""), ("mad", AIRPORT, ""), ("madrid", None, ""),
              ("barcelona", None, "")],
    "netherlands": [("den haag", None, ""), ("the hague", None, ""), ("ams", AIRPORT, ""), ("amsterdam", None, ""),
                    ("schiphol", None, "")],
    "switzerland": [("genf", None, ""), ("ginevra", None, ""), ("luzern", None, ""), ("zrh", AIRPORT, ""), ("zurich", None, ""),
                    ("geneve", None, ""), ("geneva", None, "")],
    "portugal": [("lissabon", None, ""), ("lis", AIRPORT, ""), ("lisboa", None, ""),
                 ("lisbon", None, ""), ("porto", None, "")],
    "ireland-and-northern-ireland": [("dub", AIRPORT, ""),
                                     ("dublin", None, ""),
                                     ("baile atha cliath", None, "")],
    "austria": [("vienne", None, ""), ("salzburg", None, ""), ("vie", AIRPORT, ""), ("wien", None, ""),
                ("vienna", None, "")],
    "belgium": [("antwerpen", None, ""), ("anvers", None, ""), ("antwerp", None, ""), ("bru", AIRPORT, ""), ("bruxelles", None, ""),
                ("brussel", None, ""), ("brussels", None, "")],
    # Next 30.
    "pakistan": [("khi", AIRPORT, ""), ("karachi", None, ""), ("lahore", None, ""),
                 ("کراچی", None, "")],
    "bangladesh": [("dac", AIRPORT, ""), ("dhaka", None, ""), ("ঢাকা", None, "")],
    "turkey": [("ist", AIRPORT, ""), ("istanbul", None, ""), ("ankara", None, ""),
               ("estambul", None, "")],
    "israel": [("tlv", AIRPORT, ""), ("tel aviv", None, ""),
               ("jerusalem", None, ""), ("ירושלים", None, "")],
    "palestine": [("ramallah", None, ""), ("bethlehem", None, ""), ("gaza", None, "")],
    "iran": [("ika", AIRPORT, ""), ("tehran", None, ""), ("تهران", None, "")],
    "kazakhstan": [("ala", AIRPORT, ""), ("almaty", None, ""), ("алматы", None, "")],
    "cambodia": [("kti", AIRPORT, ""), ("phnom penh", None, ""),
                 ("ភ្នំពេញ", None, ""), ("siem reap", None, "")],
    "myanmar": [("rgn", AIRPORT, ""), ("yangon", None, ""), ("ရန်ကုန်", None, "")],
    "laos": [("vte", AIRPORT, ""), ("vientiane", None, ""), ("ວຽງຈັນ", None, "")],
    "brazil": [("gru", AIRPORT, ""), ("sao paulo", None, ""),
               ("rio de janeiro", None, "")],
    "argentina": [("eze", AIRPORT, ""), ("buenos aires", None, "")],
    "colombia": [("bog", AIRPORT, ""), ("bogota", None, ""), ("medellin", None, "")],
    "chile": [("scl", AIRPORT, ""), ("santiago", None, "")],
    "peru": [("lim", AIRPORT, ""), ("lima", None, ""), ("cusco", None, "")],
    "egypt": [("cai", AIRPORT, ""), ("cairo", None, ""), ("القاهرة", None, "")],
    "morocco": [("cmn", AIRPORT, ""), ("casablanca", None, ""),
                ("marrakech", None, "")],
    "south-africa": [("jnb", AIRPORT, ""), ("johannesburg", None, ""),
                     ("cape town", None, ""), ("kaapstad", None, "")],
    "nigeria": [("los", AIRPORT, ""), ("lagos", None, ""), ("abuja", None, "")],
    "kenya": [("nbo", AIRPORT, ""), ("nairobi", None, ""), ("mombasa", None, "")],
    "russia": [("svo", AIRPORT, ""), ("moscow", None, ""), ("москва", None, ""),
               ("moskau", None, ""), ("saint petersburg", None, "")],
    "poland": [("waw", AIRPORT, ""), ("warsaw", None, ""), ("warszawa", None, ""),
               ("varsavia", None, "")],
    "sweden": [("arn", AIRPORT, ""), ("stockholm", None, "")],
    "norway": [("osl", AIRPORT, ""), ("oslo", None, "")],
    "denmark": [("cph", AIRPORT, ""), ("copenhagen", None, ""),
                ("kobenhavn", None, "")],
    "finland": [("hel", AIRPORT, ""), ("helsinki", None, ""),
                ("helsingfors", None, "")],
    "greece": [("ath", AIRPORT, ""), ("athens", None, ""), ("αθηνα", None, "")],
    "czech-republic": [("prg", AIRPORT, ""), ("prague", None, ""),
                       ("praha", None, ""), ("prag", None, "")],
    "hungary": [("bud", AIRPORT, ""), ("budapest", None, "")],
    "romania": [("otp", AIRPORT, ""), ("bucharest", None, ""),
                ("bucuresti", None, "")],
    "ukraine": [("kbp", AIRPORT, ""), ("kyiv", None, ""), ("київ", None, ""),
                ("kiev", None, "")],
    # Third 30.
    "ethiopia": [("add", AIRPORT, ""), ("addis ababa", None, ""), ("አዲስ አበባ", None, "")],
    "congo-democratic-republic": [("fih", AIRPORT, ""), ("kinshasa", None, "")],
    "tanzania": [("dar", AIRPORT, ""), ("dar es salaam", None, ""), ("zanzibar", None, "")],
    "uganda": [("ebb", AIRPORT, ""), ("kampala", None, "")],
    "ghana": [("acc", AIRPORT, ""), ("accra", None, ""), ("kumasi", None, "")],
    "algeria": [("alg", AIRPORT, ""), ("alger", None, ""), ("algiers", None, ""),
                ("الجزائر", None, "")],
    "tunisia": [("tun", AIRPORT, ""), ("tunis", None, ""), ("تونس", None, "")],
    "mauritius": [("mru", AIRPORT, ""), ("port louis", None, "")],
    "uzbekistan": [("tas", AIRPORT, ""), ("tashkent", None, ""), ("toshkent", None, ""),
                   ("samarkand", None, "")],
    "iraq": [("bgw", AIRPORT, ""), ("baghdad", None, ""), ("بغداد", None, ""),
             ("erbil", None, "")],
    "jordan": [("amm", AIRPORT, ""), ("amman", None, ""), ("عمان", None, ""),
               ("petra", None, "")],
    "maldives": [("mle", AIRPORT, ""), ("male", None, "")],
    "bhutan": [("pbh", AIRPORT, ""), ("thimphu", None, ""), ("paro", None, "")],
    "georgia": [("tbs", AIRPORT, ""), ("tbilisi", None, ""), ("თბილისი", None, ""),
                ("batumi", None, "")],
    "azerbaijan": [("gyd", AIRPORT, ""), ("baku", None, ""), ("baki", None, "")],
    "croatia": [("zag", AIRPORT, ""), ("zagreb", None, ""), ("dubrovnik", None, "")],
    "bulgaria": [("sof", AIRPORT, ""), ("sofia", None, ""), ("софия", None, "")],
    "serbia": [("beg", AIRPORT, ""), ("belgrade", None, ""), ("beograd", None, ""),
               ("београд", None, "")],
    "slovakia": [("bts", AIRPORT, ""), ("bratislava", None, "")],
    "iceland": [("kef", AIRPORT, ""), ("reykjavik", None, "")],
    "cyprus": [("lca", AIRPORT, ""), ("nicosia", None, ""), ("limassol", None, "")],
    "lithuania": [("vno", AIRPORT, ""), ("vilnius", None, ""), ("wilno", None, "")],
    "estonia": [("tll", AIRPORT, ""), ("tallinn", None, "")],
    "cuba": [("hav", AIRPORT, ""), ("havana", None, ""), ("la habana", None, "")],
    "dominican-republic": [("puj", AIRPORT, ""), ("sdq", AIRPORT, ""),
                           ("santo domingo", None, ""), ("punta cana", None, "")],
    "haiti": [("pap", AIRPORT, ""), ("port au prince", None, "")],
    "costa-rica": [("sjo", AIRPORT, ""), ("san jose", None, "")],
    "ecuador": [("uio", AIRPORT, ""), ("quito", None, ""), ("guayaquil", None, "")],
    "venezuela": [("ccs", AIRPORT, ""), ("caracas", None, "")],
    "uruguay": [("mvd", AIRPORT, ""), ("montevideo", None, "")],
    "fiji": [("nan", AIRPORT, ""), ("suva", None, ""), ("nadi", None, "")],
    # Fourth 30.
    "slovenia": [("lju", AIRPORT, ""), ("ljubljana", None, ""), ("lubiana", None, "")],
    "latvia": [("rix", AIRPORT, ""), ("riga", None, "")],
    "luxembourg": [("lux", AIRPORT, ""), ("luxembourg", None, ""), ("letzebuerg", None, "")],
    "albania": [("tia", AIRPORT, ""), ("tirana", None, ""), ("tirane", None, "")],
    "bosnia-herzegovina": [("sjj", AIRPORT, ""), ("sarajevo", None, ""), ("mostar", None, "")],
    "macedonia": [("skp", AIRPORT, ""), ("skopje", None, ""), ("скопје", None, "")],
    "montenegro": [("tgd", AIRPORT, ""), ("podgorica", None, ""), ("kotor", None, "")],
    "malta": [("mla", AIRPORT, ""), ("valletta", None, "")],
    "moldova": [("rmo", AIRPORT, ""), ("chisinau", None, "")],
    "bolivia": [("vvi", AIRPORT, ""), ("la paz", None, ""), ("santa cruz de la sierra", None, "")],
    "paraguay": [("asu", AIRPORT, ""), ("asuncion", None, "")],
    "guatemala": [("gua", AIRPORT, ""), ("guatemala", None, ""), ("antigua guatemala", None, "")],
    "honduras": [("sap", AIRPORT, ""), ("tegucigalpa", None, "")],
    "el-salvador": [("sal", AIRPORT, ""), ("san salvador", None, "")],
    "nicaragua": [("mga", AIRPORT, ""), ("managua", None, "")],
    "panama": [("pty", AIRPORT, ""), ("panama", None, "")],
    "jamaica": [("kin", AIRPORT, ""), ("mbj", AIRPORT, ""), ("kingston", None, ""),
                ("montego bay", None, "")],
    "senegal": [("dss", AIRPORT, ""), ("dakar", None, "")],
    "gambia": [("bjl", AIRPORT, ""), ("banjul", None, "")],
    "ivory-coast": [("abj", AIRPORT, ""), ("abidjan", None, ""), ("yamoussoukro", None, "")],
    "cameroon": [("dla", AIRPORT, ""), ("douala", None, ""), ("yaounde", None, "")],
    "angola": [("nbj", AIRPORT, ""), ("luanda", None, "")],
    "mozambique": [("mpm", AIRPORT, ""), ("maputo", None, "")],
    "madagascar": [("tnr", AIRPORT, ""), ("antananarivo", None, "")],
    "zambia": [("lun", AIRPORT, ""), ("lusaka", None, ""), ("livingstone", None, "")],
    "zimbabwe": [("hre", AIRPORT, ""), ("harare", None, ""), ("victoria falls", None, "")],
    "afghanistan": [("kbl", AIRPORT, ""), ("kabul", None, ""), ("کابل", None, "")],
    "armenia": [("evn", AIRPORT, ""), ("yerevan", None, ""), ("երևան", None, "")],
    "lebanon": [("bey", AIRPORT, ""), ("beirut", None, ""), ("بيروت", None, "")],
    "kyrgyzstan": [("bsz", AIRPORT, ""), ("bishkek", None, ""), ("бишкек", None, "")],
    "papua-new-guinea": [("pom", AIRPORT, ""), ("port moresby", None, "")],
    # Every other country and territory (2026-12-15)
    "hong-kong": [("hkg", AIRPORT, ""), ("hong kong", None, ""), ("香港", None, ""),
                  ("tsim sha tsui", None, ""), ("mong kok", None, "")],
    "macau": [("mfm", AIRPORT, ""), ("macau", None, ""), ("澳門", None, "")],
    "andorra": [("andorra la vella", None, "")],
    "bahamas": [("nas", AIRPORT, ""), ("nassau", None, "")],
    "belarus": [("msq", AIRPORT, ""), ("minsk", None, ""), ("мінск", None, "")],
    "belize": [("bze", AIRPORT, ""), ("belmopan", None, ""), ("belize city", None, "")],
    "benin": [("coo", AIRPORT, ""), ("cotonou", None, ""), ("porto-novo", None, "")],
    "botswana": [("gbe", AIRPORT, ""), ("gaborone", None, "")],
    "burkina-faso": [("oua", AIRPORT, ""), ("ouagadougou", None, "")],
    "burundi": [("bjm", AIRPORT, ""), ("bujumbura", None, ""), ("gitega", None, "")],
    "cape-verde": [("rai", AIRPORT, ""), ("praia", None, "")],
    "central-african-republic": [("bgf", AIRPORT, ""), ("bangui", None, "")],
    "chad": [("ndj", AIRPORT, ""), ("n'djamena", None, "")],
    "congo-brazzaville": [("bzv", AIRPORT, ""), ("brazzaville", None, ""),
                          ("pointe-noire", None, "")],
    "cook-islands": [("rar", AIRPORT, ""), ("avarua", None, "")],
    "djibouti": [("jib", AIRPORT, ""), ("djibouti", None, "")],
    "east-timor": [("dil", AIRPORT, ""), ("dili", None, "")],
    "equatorial-guinea": [("ssg", AIRPORT, ""), ("malabo", None, "")],
    "eritrea": [("asm", AIRPORT, ""), ("asmara", None, "")],
    "faroe-islands": [("fae", AIRPORT, ""), ("torshavn", None, "")],
    "gabon": [("lbv", AIRPORT, ""), ("libreville", None, "")],
    "greenland": [("nuuk", None, "")],
    "guinea": [("cky", AIRPORT, ""), ("conakry", None, "")],
    "guinea-bissau": [("oxb", AIRPORT, ""), ("bissau", None, "")],
    "guyana": [("geo", AIRPORT, ""), ("georgetown", None, "")],
    "guyane": [("cay", AIRPORT, ""), ("cayenne", None, "")],
    "kiribati": [("trw", AIRPORT, ""), ("tarawa", None, "")],
    "lesotho": [("msu", AIRPORT, ""), ("maseru", None, "")],
    "liberia": [("rob", AIRPORT, ""), ("monrovia", None, "")],
    "libya": [("tripoli", None, ""), ("benghazi", None, ""), ("طرابلس", None, "")],
    "liechtenstein": [("vaduz", None, "")],
    "malawi": [("llw", AIRPORT, ""), ("lilongwe", None, ""), ("blantyre", None, "")],
    "mali": [("bko", AIRPORT, ""), ("bamako", None, "")],
    "marshall-islands": [("maj", AIRPORT, ""), ("majuro", None, "")],
    "mauritania": [("nkc", AIRPORT, ""), ("nouakchott", None, "")],
    "micronesia": [("pni", AIRPORT, ""), ("palikir", None, "")],
    "monaco": [("monaco", None, ""), ("monte carlo", None, "")],
    "namibia": [("wdh", AIRPORT, ""), ("windhoek", None, "")],
    "nauru": [("inu", AIRPORT, ""), ("yaren", None, "")],
    "new-caledonia": [("nou", AIRPORT, ""), ("noumea", None, "")],
    "niger": [("nim", AIRPORT, ""), ("niamey", None, "")],
    "niue": [("iue", AIRPORT, ""), ("alofi", None, "")],
    "north-korea": [("fnj", AIRPORT, ""), ("pyongyang", None, ""), ("평양", None, "")],
    "palau": [("ror", AIRPORT, ""), ("koror", None, "")],
    "pitcairn-islands": [("adamstown", None, "")],
    "polynesie-francaise": [("ppt", AIRPORT, ""), ("papeete", None, ""),
                            ("bora bora", None, "")],
    "rwanda": [("kgl", AIRPORT, ""), ("kigali", None, "")],
    "saint-helena-ascension-and-tristan-da-cunha": [("hle", AIRPORT, ""),
                                                    ("jamestown", None, "")],
    "samoa": [("apw", AIRPORT, ""), ("apia", None, "")],
    "sao-tome-and-principe": [("tms", AIRPORT, ""), ("sao tome", None, "")],
    "seychelles": [("sez", AIRPORT, ""), ("victoria", None, "")],
    "sierra-leone": [("fna", AIRPORT, ""), ("freetown", None, "")],
    "solomon-islands": [("hir", AIRPORT, ""), ("honiara", None, "")],
    "somalia": [("mgq", AIRPORT, ""), ("mogadishu", None, ""), ("hargeisa", None, "")],
    "south-sudan": [("jub", AIRPORT, ""), ("juba", None, "")],
    "sudan": [("khartoum", None, ""), ("port sudan", None, ""), ("الخرطوم", None, "")],
    "suriname": [("pbm", AIRPORT, ""), ("paramaribo", None, "")],
    "swaziland": [("sho", AIRPORT, ""), ("mbabane", None, ""), ("manzini", None, "")],
    "syria": [("dam", AIRPORT, ""), ("damascus", None, ""), ("aleppo", None, ""),
              ("دمشق", None, "")],
    "tajikistan": [("dyu", AIRPORT, ""), ("dushanbe", None, ""), ("душанбе", None, "")],
    "togo": [("lfw", AIRPORT, ""), ("lome", None, "")],
    "tokelau": [("fakaofo", None, "")],
    "tonga": [("tbu", AIRPORT, ""), ("nuku'alofa", None, "")],
    "turkmenistan": [("asb", AIRPORT, ""), ("ashgabat", None, "")],
    "tuvalu": [("fun", AIRPORT, ""), ("funafuti", None, "")],
    "us-puerto-rico": [("sju", AIRPORT, ""), ("san juan", None, ""), ("ponce", None, "")],
    "us-us-virgin-islands": [("stt", AIRPORT, ""), ("charlotte amalie", None, "")],
    "vanuatu": [("vli", AIRPORT, ""), ("port vila", None, "")],
    "wallis-et-futuna": [("wls", AIRPORT, ""), ("mata-utu", None, "")],
    "yemen": [("sanaa", None, ""), ("aden", None, ""), ("صنعاء", None, "")],
    "kosovo": [("prn", AIRPORT, ""), ("pristina", None, ""), ("prishtina", None, ""),
               ("prizren", None, "")],
    "comores": [("hah", AIRPORT, ""), ("moroni", None, "")],
    "isle-of-man": [("iom", AIRPORT, ""), ("douglas", None, "")],
    "bermuda": [("bda", AIRPORT, ""), ("hamilton", None, "")],
    "falklands": [("stanley", None, "")],
    "guadeloupe": [("ptp", AIRPORT, ""), ("pointe-a-pitre", None, "")],
    "martinique": [("fdf", AIRPORT, ""), ("fort-de-france", None, "")],
    "reunion": [("run", AIRPORT, ""), ("saint-denis", None, "")],
    "mayotte": [("dza", AIRPORT, ""), ("mamoudzou", None, "")],
    "antigua-and-barbuda": [("anu", AIRPORT, ""), ("st. john's", None, "")],
    "anguilla": [("axa", AIRPORT, ""), ("the valley", None, "")],
    "aruba": [("aua", AIRPORT, ""), ("oranjestad", None, "")],
    "barbados": [("bgi", AIRPORT, ""), ("bridgetown", None, "")],
    "saint-barthelemy": [("sbh", AIRPORT, ""), ("gustavia", None, "")],
    "curacao": [("cur", AIRPORT, ""), ("willemstad", None, "")],
    "dominica": [("dom", AIRPORT, ""), ("roseau", None, "")],
    "grenada": [("gnd", AIRPORT, ""), ("st. george's", None, "")],
    "saint-kitts-and-nevis": [("skb", AIRPORT, ""), ("basseterre", None, "")],
    "cayman-islands": [("gcm", AIRPORT, ""), ("george town", None, "")],
    "saint-lucia": [("uvf", AIRPORT, ""), ("castries", None, "")],
    "saint-martin": [("marigot", None, "")],
    "montserrat": [("mni", AIRPORT, ""), ("brades", None, "")],
    "sint-maarten": [("sxm", AIRPORT, ""), ("philipsburg", None, "")],
    "turks-and-caicos": [("pls", AIRPORT, ""), ("cockburn town", None, "")],
    "trinidad-and-tobago": [("pos", AIRPORT, ""), ("port of spain", None, ""),
                            ("san fernando", None, "")],
    "saint-vincent-and-the-grenadines": [("svd", AIRPORT, ""), ("kingstown", None, "")],
    "british-virgin-islands": [("eis", AIRPORT, ""), ("road town", None, "")],
    "american-samoa": [("ppg", AIRPORT, ""), ("pago pago", None, "")],
    "guam": [("gum", AIRPORT, ""), ("hagatna", None, ""), ("tamuning", None, "")],
    "northern-mariana-islands": [("spn", AIRPORT, ""), ("saipan", None, "")],
    "guernsey": [("gci", AIRPORT, ""), ("st peter port", None, "")],
    "jersey": [("jer", AIRPORT, ""), ("st helier", None, "")],
    "gibraltar": [("gib", AIRPORT, ""), ("gibraltar", None, "")],
    "san-marino": [("san marino", None, ""), ("serravalle", None, "")],
    "vatican-city": [("vatican", None, "")],
}


def find(db: sqlite3.Connection, query: str, kinds, contains: str):
    words = tokens(query)
    if not words:
        return None
    ids = None
    for w in words:
        found = {r[0] for r in db.execute(
            "SELECT id FROM tokens WHERE tok = ?", (w,))}
        ids = found if ids is None else ids & found
        if not ids:
            return None
    for (i,) in [(i,) for i in sorted(ids)]:
        name, en, kind = db.execute(
            "SELECT name, name_en, kind FROM places WHERE id = ?", (i,)
        ).fetchone()
        if kinds and kind not in kinds:
            continue
        if contains and contains.lower() not in f"{name} {en}".lower():
            continue
        return f"{name}" + (f" ({en})" if en else "")
    return None


def main() -> int:
    folder = Path(sys.argv[1])
    for gz in sorted(folder.glob("*.db.gz")):
        db_path = gz.with_suffix("")
        if gz.name != "base.db.gz" and not db_path.exists():
            with gzip.open(gz, "rb") as g, open(db_path, "wb") as f:
                shutil.copyfileobj(g, f)
    misses = 0
    for db_path in sorted(folder.glob("*.db")):
        pid = db_path.stem
        if pid == "base":
            continue
        db = sqlite3.connect(db_path)
        n = db.execute("SELECT count(*) FROM places").fetchone()[0]
        en = db.execute(
            "SELECT count(*) FROM places WHERE name_en IS NOT NULL").fetchone()[0]
        kinds = dict(db.execute(
            "SELECT kind, count(*) FROM places GROUP BY kind"))
        print(f"\n== {pid}: {n:,} places | airports {kinds.get(30, 0)} "
              f"| rail {kinds.get(10, 0) + kinds.get(11, 0)} "
              f"| bus stops {kinds.get(21, 0):,} | with English name {en:,}")
        for q, k, c in CHECKS.get(pid, []):
            hit = find(db, q, k, c)
            if not hit:
                misses += 1
            print(f"   {'ok ' if hit else 'MISS'} {q!r:26} -> {hit or ''}")
        if pid not in CHECKS:
            print("   (no checks written for this country yet)")
    print(f"\n{misses} missing")
    return 1 if misses else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
