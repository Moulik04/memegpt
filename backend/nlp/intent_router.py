"""
LLM intent-routing layer — powered by a local Ollama model (zero cost).

Features:
  - Few-shot RAG: semantically similar examples retrieved from ChromaDB injected into prompt
  - avoid_templates: conversation memory prevents template repetition within a session
  - JSON normalization: handles 3 common LLM output format deviations
  - Retry with strict prompt + lower temperature on parse failure
  - A rate limit is waited out and the same prompt sent again, never answered
    with the retry prompt. If there is no time to wait, the caller is told
    the pick could not be made (is_busy_fallback)
  - Hard fallback: always returns a valid IntentResponse — never raises to the caller
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
from pydantic import ValidationError

import telemetry
from config import get_settings
from image_processing.template_configs import DEFAULT_BOX_DESCRIPTIONS, get_config
from nlp.llm_client import RateLimited, call_llm, daily_limit_active, strip_markdown
from schemas import IntentResponse
from vector_db.chroma_client import list_template_ids, query_similar_memes
from vector_db.examples_store import get_similar_examples

_FALLBACK_TEMPLATES = [
    "drake", "distracted_boyfriend", "this_is_fine", "change_my_mind",
    "expanding_brain", "two_buttons", "one_does_not_simply",
    "woman_yelling_at_cat", "surprised_pikachu", "grus_plan",
    "mocking_spongebob", "hide_the_pain_harold", "buff_doge_vs_cheems",
    "batman_slapping_robin", "drunk_friend_caught",
    # Indian templates
    "baburao", "raju_hera_pheri", "srk_ddlj", "dhoni_calm",
    "circuit_plan", "jethalal_panic", "alliswel", "mogambo_khush", "sholay_gabbar",
]

# Always included in every prompt regardless of RAG results
_CORE_TEMPLATE_IDS = [
    "drake", "distracted_boyfriend", "grus_plan", "woman_yelling_at_cat",
    "expanding_brain", "two_buttons", "surprised_pikachu",
    "hide_the_pain_harold", "this_is_fine", "mocking_spongebob",
    "change_my_mind", "batman_slapping_robin",
    "buff_doge_vs_cheems", "boardroom_meeting_suggestion",
    "epic_handshake", "evil_kermit", "panik_kalm_panik", "tuxedo_winnie_the_pooh",
]

USE_WHEN: dict[str, str] = {
    # --- Core templates (explicitly configured layouts) ---
    "drake":                   "SETTLED PREFERENCE: A verdict already reached — smugly reject option A, endorse option B; no agonizing, no conflict. NOT for undecided dilemmas (two_buttons), inner temptation (evil_kermit), two people arguing (woman_yelling_at_cat), or strong-vs-weak decay (buff_doge_vs_cheems).",
    "distracted_boyfriend":    "DISLOYAL WANDERING EYE: You already HAVE or committed to one thing, and you're openly checking out a shiny new thing while the committed thing watches — a three-label love triangle. NOT for abandoning a plan mid-journey (left_exit_12) and NOT for refusing a task (uno_draw_25_cards).",
    "grus_plan":               "SELF-AUTHORED PLAN BACKFIRE: Presenting YOUR OWN numbered plan and only noticing at the final panel that one step is a disaster — panel 4 repeats panel 3 verbatim with dawning horror. Requires an actual multi-step plan; NOT a two-person exchange (anakin_padme) and NOT an emotional sequence (panik_kalm_panik).",
    "woman_yelling_at_cat":    "SCREAMING VS DEADPAN ARGUMENT: Two DIFFERENT parties in an actual exchange — one hurls a furious emotional accusation, the other replies with a calm dismissive one-liner. Requires a back-and-forth; NOT a comparison (drake, buff_doge_vs_cheems) and NOT one person's inner conflict (evil_kermit).",
    "expanding_brain":         "ENLIGHTENMENT LADDER: FOUR independent, alternative approaches to the SAME problem, ranked from basic to ironically transcendent — often praising the dumbest method as genius. The levels are separate options, not a causal chain. NOT a 2-step rephrase (tuxedo_winnie_the_pooh).",
    "two_buttons":             "UNDECIDED SWEATY DILEMMA: Paralyzed between two mutually exclusive options with NO winner picked — the sweating indecision IS the joke. NOT for choices already made (drake), good-vs-evil conscience (evil_kermit), or two-party arguments (woman_yelling_at_cat).",
    "always_has_been":         "IRONIC 'IT ALWAYS WAS': Revealing that a surprising or dark truth was secretly true the entire time, recontextualizing everything that came before. E.g. realizing the 'random' outage was actually planned maintenance nobody announced. A single flat reveal, not a gradual escalation; NOT unmasking a specific hidden culprit (scooby_doo_mask_reveal) and NOT confronting an uncomfortable truth about yourself (the_scroll_of_truth).",
    "batman_slapping_robin":   "SHARP MID-SENTENCE CORRECTION: Interrupting someone before they finish, cutting them off hard to correct or contradict what they're saying — the interruption itself is forceful, not gentle. E.g. cutting off a teammate mid-explanation because their approach is wrong. NOT for a slow technically-true-but-wrong reveal (well_yes_but_actually_no).",
    "buff_doge_vs_cheems":     "STRONG-THEN VS WEAK-NOW: Third-person comparison of two EXTERNAL versions of the same thing — glorious/tough version vs pathetic/degraded version (past vs present, theirs vs ours). Nobody is choosing anything; NOT for preferences (drake), inner temptation (evil_kermit), or arguments (woman_yelling_at_cat).",
    "surprised_pikachu":       "SHOCKED BY YOUR OWN OBVIOUS CONSEQUENCES: Wide-eyed surprise at an outcome that was completely predictable given your own actions — the shock is the joke, since anyone else could see it coming. E.g. shocked that skipping tests broke production. NOT someone else's disappointing counter-offer (pawn_stars_best_i_can_do).",
    "left_exit_12":            "LAST-SECOND SWERVE: Mid-journey, violently veering off the sensible planned ROUTE toward a tempting exit — the joke is the sudden reckless course-change in motion. The abandoned thing is a plan or intention, not a partner or possession (that's distracted_boyfriend); NOT pure task-avoidance (uno_draw_25_cards).",
    "change_my_mind":          "DEBATE-ME SIGN: ONE bold, genuinely debatable opinion stated flatly as fact, daring the world to argue. Single statement, no progression, no rephrasing; NOT for fancy synonyms (tuxedo_winnie_the_pooh) or multi-step reasoning (expanding_brain).",
    "anakin_padme":            "UNANSWERED '...RIGHT?': A two-speaker dialogue — one states something, the other optimistically assumes the good interpretation ('...right?') and is met with dead silence. Requires an assumption left hanging between two parties; NOT your own plan failing (grus_plan) and NOT solo panic beats (panik_kalm_panik).",
    # --- Standard top/bottom single-panel templates ---
    "this_is_fine":            "Denial mode — sitting in literal chaos or disaster and refusing to acknowledge it; only fill 'situation' box describing the chaos — 'this is fine' is already printed in the image; NOT for happy discoveries or good news",
    "boardroom_meeting_suggestion": "GROUP PILE-ON, IDEA REJECTED: An idea gets suggested in a meeting, everyone in the room enthusiastically piles onto the SAME bad take, then it gets thrown out. E.g. a team all agreeing on a risky shortcut before the boss shuts it down. Requires a group unanimously agreeing on one idea that then fails; NOT a two-sided circular argument (american_chopper_argument).",
    "one_does_not_simply":     "SECRETLY HARD TASK: Declaring that something everyone assumes is easy is actually very difficult — a solemn, mock-epic warning. E.g. 'one does not simply merge without a code review,' or 'one does not simply skip leg day.' A single declarative statement, not a comparison or dialogue; NOT a debatable opinion stated as fact (change_my_mind).",
    "mocking_spongebob":       "MOCKING ALTERNATING-CAPS REPETITION: Repeating someone's exact words back at them in aLtErNaTiNg CaPs to mock how dumb or entitled they sound. Must quote the person's own words; NOT for watching someone's downfall in silence (disaster_girl) and NOT a sharp interrupting correction (batman_slapping_robin).",
    "hide_the_pain_harold":    "SMILING THROUGH IT: A forced, pained smile projecting 'everything's fine' while quietly suffering or faking understanding underneath. E.g. nodding along in a meeting you don't understand. NOT genuinely not caring at all (chill_guy).",
    "futurama_fry":            "SUSPICIOUS SQUINT: Narrowed eyes, not quite convinced — wondering if something is genuinely real or just another dumb thing pretending to be legitimate. E.g. squinting at a 'limited time' sale that's been running for months. NOT actively working through a problem (math_lady).",
    "ancient_aliens":          "BLAME THE CONSPIRACY: Reaching for an absurd conspiracy-theory explanation for something that has a totally mundane, obvious cause. E.g. blaming Mercury retrograde for a bad Wi-Fi day. NOT a genuine unhinged pattern-connecting spiral (charlie_conspiracy_always_sunny_in_philidelphia).",
    "disaster_girl":           "SMUG SATISFACTION AT SOMEONE ELSE'S DOWNFALL: A quiet, satisfied smirk while chaos unfolds around or because of someone else — not gloating out loud, not mocking their words, just enjoying the moment. E.g. watching a rival's presentation crash after they dismissed your warning. NOT mockingly repeating someone's own words back at them (mocking_spongebob).",
    "monkey_puppet":           "AWKWARD SIDE-EYE: Silently glancing away, unsure how to react to something uncomfortable just said or done — the awkwardness IS the joke, no words needed. E.g. the room going quiet after an inappropriate joke. NOT wordless profound disappointment (disappointed_black_guy) and NOT being caught together in public (kiss_cam_caught) — this is quiet discomfort, not a verdict or an exposure.",
    "oprah":                   "EVERYBODY GETS ONE: 'You get an X! You get an X!' — distributing the same thing to literally everyone in the room, generous or absurdly indiscriminate. E.g. every team getting blamed equally for one person's mistake. NOT unanimous collective rejection of one thing (all_my_homies_hate) — this is everyone RECEIVING something, not agreeing against it.",
    "grandma_finds_the_internet": "OUT-OF-TOUCH DIGITAL CONFUSION: An older or out-of-touch person encountering modern tech or internet culture and being completely baffled by it. E.g. a relative replying-all to a group chat by accident.",
    "trade_offer":             "LOPSIDED TRADE PROPOSAL: 'I receive X. You receive Y.' — a flatly stated, wildly unbalanced trade, presented as if it's a fair deal. E.g. 'I receive credit for the project. You receive the 2am debugging session.' Ironic or one-sided exchanges. NOT a disappointing counter in an actual negotiation (pawn_stars_best_i_can_do) — this is a flat statement, not a response to an ask.",
    "is_this_a_pigeon":        "CONFIDENT WRONG LABEL: Pointing at something and confidently, earnestly misidentifying it as something else entirely. E.g. calling a routine bug fix a 'major feature,' or mistaking a rerun for new content. NOT a claimed-identical comparison of two real things (theyre_the_same_picture).",
    "drunk_friend_caught":     "Someone caught on camera with a dazed, confused, blackout-adjacent stare — 'wait what's happening'; perfect for drunk friend moments, being caught off guard, pretending to be sober, POV phone-in-face surprise, or general dissociation at a social event. NOT a knowing side-eye reaction to something someone else said (monkey_puppet) and NOT being caught together with someone else (kiss_cam_caught) — this is solo disorientation.",

    # --- Full catalog — file-stem-matched keys so ChromaDB lookups resolve correctly ---
    "epic_handshake":          "UNLIKELY COMMON GROUND: Two rivals, enemies, or opposites shaking hands because they discover they agree on exactly one specific thing, despite disliking everything else about each other. E.g. two feuding coworkers bonding over hating the same broken tool. NOT continued disagreement (american_chopper_argument, woman_yelling_at_cat) — this requires an actual moment of agreement.",
    "evil_kermit":             "INNER DEVIL DIALOGUE: One person, two inner voices — sensible self says the responsible thing, hooded dark self whispers the irresponsible temptation ('me:' vs 'also me:'). NOT for comparing external things (drake, buff_doge_vs_cheems), rational 50/50 choices (two_buttons), or two different people in conflict (woman_yelling_at_cat).",
    "tuxedo_winnie_the_pooh":  "VOCABULARY UPGRADE: The exact same statement said twice — plain wording, then a needlessly fancy rephrasing with ZERO change in meaning. Exactly 2 levels; NOT a 4-step escalation (expanding_brain) and NOT an actual opinion or claim (change_my_mind).",
    "panik_kalm_panik":        "PANIC WHIPLASH: Three emotional beats in sequence — alarming thing, then a reassuring detail that calms you, then a realization that makes it WORSE than before. About one person's feelings over time; NOT a numbered plan (grus_plan) and NOT a dialogue with dashed assumptions (anakin_padme).",
    "imagination_spongebob":   "SARCASTIC AIR-QUOTE LABEL: Presenting something with a mocking, grandiose, or ironic title via an imaginary rainbow — the label itself is the joke. E.g. imagining 'the perfect candidate' for a role that doesn't exist.",
    "squidward_window":        "LURKING ENVIOUS OUTSIDER: Watching something enviously or judgmentally from behind a curtain or window — uninvited, quietly resentful, not part of it. E.g. watching a coworker's project get praised while yours goes unnoticed. NOT excited/neutral observation from outside (megamind_peeking) — this is specifically envy or judgment.",
    "sleeping_shaq":           "SELECTIVE INSOMNIA: Wide awake and unable to sleep about one specific thing, yet completely unbothered (or instantly asleep) about something objectively more important. E.g. losing sleep over a typo in a Slack message but sleeping fine before a huge presentation.",
    "uno_draw_25_cards":       "AVOIDANCE AT ABSURD COST: Offered one small reasonable action ('just do/say/admit X') and choosing a massive self-inflicted penalty instead. Pure refusal — there is NO tempting alternative being chased. NOT for a tempting distraction pulling you away (distracted_boyfriend) or a last-second swerve toward something else (left_exit_12) — both of those chase something; this chooses nothing.",
    "leonardo_dicaprio_cheers": "LEO'S SATISFIED TOAST: Raising a glass while pointing — savoring the exact moment you spotted, achieved, or nailed something, mid-celebration; smug satisfaction, not mockery. E.g. clocking a plot twist coming from a mile away. NOT laughing at something ridiculous (laughing_leo).",
    "laughing_leo":            "LEO POINTING AND LAUGHING: Spotted something absurd and can't stop laughing while pointing at it — mockery or delighted disbelief, not quiet satisfaction. E.g. catching a typo in a company-wide email. NOT a smug toast at a well-earned moment (leonardo_dicaprio_cheers).",
    "all_my_homies_hate":      "UNANIMOUS GROUP DISDAIN: 'All my homies hate X' — a flat rallying cry declaring collective, unanimous rejection of one specific thing. E.g. 'all my homies hate daylight saving time,' or 'all my homies hate surprise meetings.' NOT everyone receiving something (oprah) — this is collective rejection, not distribution.",
    "spiderman_pointing_at_spiderman": "TWO-WAY MUTUAL BLAME: Exactly two identical or interchangeable things or people, each accusing the other of being the fake, the problem, or the imposter. E.g. two coworkers each blaming the other for a missed deadline. NOT for three parties (spider_man_triple) and NOT an armed two-person stalemate (who_killed_hannibal).",
    "spider_man_triple":       "THREE-WAY MUTUAL BLAME: Three separate versions of the same thing, each pointing at the other two and claiming to be the real one. E.g. three friends all insisting they had the original idea. Requires exactly three; NOT the classic two-way version (spiderman_pointing_at_spiderman).",
    "charlie_conspiracy_always_sunny_in_philidelphia": "UNHINGED CONSPIRACY BOARD: Manic red-string-and-photos energy — frantically connecting unrelated dots into an elaborate, over-the-top theory. E.g. 'proving' a coworker's rise through the company was all planned from day one. NOT a single flat mundane-explanation joke (ancient_aliens) — this is the full unhinged spiral.",
    "american_chopper_argument": "CIRCULAR SHOUTING MATCH: A back-and-forth argument across multiple panels where the same point keeps getting shouted again and again, neither side backing down — going in circles, not a group pile-on. E.g. an argument that keeps circling back to the same unresolved point in a group chat. NOT a group unanimously piling on ONE bad idea (boardroom_meeting_suggestion).",
    "flex_tape":               "OVERKILL DUCT-TAPE FIX: A wildly overconfident, disproportionate fix applied to a problem — maximum bravado, minimum actual engineering. E.g. duct-taping over a production bug instead of fixing the root cause. NOT a sincerely-delivered fake 'genius' solution (baburao) — this is knowingly slapping tape on it, not mistaking the tape for a real fix.",
    "marked_safe_from":        "TREATING A MINOR THING LIKE A DISASTER: 'Marked safe from X' — using disaster-level language for a trivial inconvenience, played completely straight. E.g. 'marked safe from Monday's stand-up meeting,' or 'marked safe from the office coffee machine breaking again.' NOT an actual visible disaster (a_train_hitting_a_school_bus) — the whole joke is that nothing serious happened.",
    "clown_applying_makeup":   "BECOMING THE CLOWN STEP BY STEP: Each panel is another step toward doing the exact dumb thing you swore you wouldn't — self-awareness arriving too late to stop it. E.g. swearing you won't check work email on vacation, then slowly doing exactly that, panel by panel. NOT a bad situation simply repeating without escalation (ah_shit_here_we_go_again).",
    "running_away_balloon":    "CHASING THE THING THAT KEEPS ESCAPING: Desperately chasing after something that keeps floating just out of reach — label the balloon with what you're chasing. E.g. chasing 'work-life balance,' or chasing a promotion that keeps getting pushed back. NOT desperate craving for more of something you already have (y_all_got_any_more_of_that) — this is chasing something you don't have and can't quite catch.",
    "absolute_cinema":         "PEAK [THING], SERIOUSLY OR IRONICALLY: Declaring something 'this is peak cinema' — either genuinely impressive or ironically overhyped for something mundane. E.g. calling a beautifully organized spreadsheet 'peak cinema,' or genuinely praising a great piece of work this way. NOT a personal toast to one specific moment you spotted (leonardo_dicaprio_cheers) — this is a broader declaration about overall quality, not a satisfied reaction.",
    "gus_fring_we_are_not_the_same": "CALM SUPERIORITY: 'We are not the same' — a composed, clinical, almost polite way of pointing out you're fundamentally better than someone else. E.g. calmly distinguishing your approach from a sloppier competitor's, without raising your voice. NOT a mocking repetition of someone's own words (mocking_spongebob) — this is quiet, not loud.",
    "star_wars_yoda":          "INVERTED MOCK-WISDOM: Yoda's backwards sentence structure used for mock-profound, exaggeratedly wise-sounding advice. E.g. 'Deploy on Friday, you must not,' or 'Debug it myself, I will.' NOT clever-sounding but flawed reasoning (roll_safe_think_about_it) — this is just backwards phrasing, the logic itself is fine.",
    "the_rock_driving":        "SUDDEN REAR-VIEW DOUBLE-TAKE: Casually driving along, then suddenly noticing something unexpected behind you and doing a surprised double-take. E.g. suddenly realizing a forgotten task is due today. NOT skeptical doubt about a claim (third_world_skeptical_kid) — this is genuine startled noticing, not suspicion.",
    "friendship_ended":        "PUBLIC REPLACEMENT ANNOUNCEMENT: 'Friendship ended with X, now Y is my best friend' — a flat, deadpan declaration that you've swapped one favorite thing, tool, or person for another. Exactly one old thing, one new thing, no ranking or escalation. E.g. switching code editors after years of loyalty. NOT a ranked ladder of increasingly better options (expanding_brain).",
    "but_that_s_none_of_my_business": "PASSIVE-AGGRESSIVE TEA-SIPPING OBSERVATION: Kermit sipping tea while pointedly observing something about someone else, then disclaiming involvement — 'but that's none of my business.' E.g. quietly noting a coworker takes credit for others' work, then pointedly saying nothing further. NOT envious or resentful watching (squidward_window) — this is smug judgment with a disclaimer, not envy.",
    "finding_neverland":       "COLLECTIVE TEARFUL DEVASTATION: An entire audience or group reduced to tears together — something hit so hard everyone's crying, sincerely or dramatically overplayed. E.g. the whole team getting emotional at a heartfelt goodbye message. NOT a group's shared anger or rejection (all_my_homies_hate) — this is shared sadness, not disdain.",
    "who_killed_hannibal":     "ARMED MUTUAL STANDOFF: Two people pointing guns at each other — a tense stalemate where both sides are equally implicated and neither will back down. E.g. two departments each blaming the other for a shared failure, neither willing to admit fault. NOT an unarmed two-way blame exchange (spiderman_pointing_at_spiderman) — this carries real tension and stakes.",
    "scooby_doo_mask_reveal":  "UNMASKING THE CULPRIT: Pulling off a villain's mask to reveal who was behind it all along — a specific hidden identity gets exposed. E.g. discovering which coworker has been taking credit for your work. NOT confronting an abstract uncomfortable truth (the_scroll_of_truth).",
    "the_scroll_of_truth":     "REJECTING AN UNCOMFORTABLE TRUTH: Opening a scroll, reading a truth about yourself or the situation, then immediately throwing it away in denial. E.g. reading your own bad code review feedback. An abstract truth, not a specific hidden person; NOT unmasking a culprit (scooby_doo_mask_reveal).",
    "sad_pablo":               "BORED, ENDLESS, HOPELESS WAITING: Standing around for something that clearly isn't coming — resigned, deflated patience, not comedic exaggeration. E.g. waiting for a reply that's never coming. NOT the literal 'waited until I died' skeleton bit (waiting_skeleton).",
    "three_headed_dragon":     "THREE UNEXPECTED ALLIES: A three-headed dragon where all three heads unexpectedly agree — for labeling three separate groups who unexpectedly share the exact same belief. E.g. three completely different departments all secretly agreeing the new policy is bad. NOT two extremes agreeing against a middle position (midwit_bell_curve) — this is three equal parties, not a horseshoe.",
    "they_don_t_know":         "SECRETLY DIFFERENT AT THE PARTY: Standing in a crowd while internally noting 'they don't know I [secret]' — feeling quietly superior, burdened, or different while blending in. E.g. attending a meeting while secretly already knowing the outcome. NOT a visual thought-bubble exposing someone ELSE's contradicting thoughts (i_bet_he_s_thinking_about_other_women) — this is your own unspoken internal narration.",
    "y_all_got_any_more_of_that": "DESPERATE FOR MORE: Wide-eyed, can't-get-enough desperation for more of something — needy, hooked, please-give-me-more energy. E.g. desperately wanting more of a great song on repeat. NOT chasing something you don't have yet and can't catch (running_away_balloon) — this is craving more of something you already have.",
    "soldier_protecting_sleeping_child": "FIERCELY GUARDING SOMETHING VULNERABLE: A soldier shielding a sleeping child from an approaching threat — protecting something innocent or vulnerable from encroaching danger. E.g. protecting a junior teammate from unfair blame. NOT hiding from a threat yourself (anime_girl_hiding_from_terminator) — this is shielding someone else, not self-preservation.",
    "pawn_stars_best_i_can_do": "DISAPPOINTING LOWBALL COUNTER-OFFER: 'Best I can do is X' — a flat, unbothered counter that's way less than what was hoped for or asked. Requires an actual back-and-forth negotiation or ask; NOT shock at an unexpected consequence (surprised_pikachu) — this is a deliberate, calm lowball, not a surprised reaction. NOT a flatly-stated one-sided trade with no negotiation (trade_offer).",
    "waiting_skeleton":        "WAITED UNTIL DEATH: So long spent waiting that you've literally become a skeleton — the wait itself is the entire joke, comedic and exaggerated. E.g. waiting on a PR review. NOT quiet resigned patience without the death imagery (sad_pablo).",
    "disappointed_black_guy":  "WORDLESS PROFOUND DISAPPOINTMENT: A flat, silent, deeply knowing disappointment — no explanation needed, you saw this coming and it still hurts. E.g. the look after a promised feature ships broken again. NOT awkward unsure side-eye (monkey_puppet) — this is a stoic, knowing verdict, not confusion.",
    "inhaling_seagull":        "WINDING UP TO SAY SOMETHING UNHINGED: Taking a huge, dramatic breath before unleashing something chaotic, too honest, or completely unfiltered. E.g. the deep breath before finally telling a coworker what you really think. NOT an ongoing back-and-forth argument (american_chopper_argument) — this is the single wind-up moment before anything is said.",
    "domino_effect":           "SMALL TRIGGER, HUGE CASCADE: A tiny domino knocking over an increasingly giant chain reaction — label the small cause and the disproportionate consequence. E.g. one typo in a config file taking down a whole production system. NOT a single person's own inattention causing their own crash (bike_fall).",
    "bike_fall":               "SELF-INFLICTED CRASH FROM DISTRACTION: Someone crashes because they were staring at something else instead of paying attention — one person, one cause, one consequence. E.g. walking into a pole while looking at your phone. NOT a cascading multi-step chain reaction (domino_effect).",
    "two_paths":               "CROSSROADS DECISION: A literal fork in the road — standing at a crossroads deciding between two real, distinct paths forward. E.g. choosing between two competing project approaches. NOT the sweaty paralysis of two_buttons — this is calmer, more deliberate.",
    "no_yes":                  "CLEAN BINARY SPLIT: A simple No/Yes contrast — one thing firmly rejected, another eagerly accepted, side by side. E.g. 'No to Monday meetings. Yes to Friday deploys.' NOT the Drake reject/approve image format (drake) — this is a plain word-for-word label, no character imagery involved.",
    "types_of_headaches_meme": "LABELED PAIN DIAGRAM: A head diagram labeling different areas of pain, each tied to a specific cause. E.g. labeling different kinds of work stress by where they 'hurt' — deadline pressure, scope creep, surprise meetings.",
    "whe_i_m_in_a_competition_and_my_opponent_is": "EFFORT MISMATCH VS COMPETITION: A side-by-side showing a huge gap in effort, skill, or preparation between you and whoever you're up against. E.g. showing up with a rough draft against a competitor's polished pitch. NOT a past-vs-present strength comparison (buff_doge_vs_cheems) — this is a same-moment gap against a rival, not decay over time.",
    "where_monkey":            "'WHERE MONKEY?': Confused, urgent searching for something that was expected to be there and is suddenly, bewilderingly missing. E.g. searching for a file that was definitely saved. NOT suddenly seeing something everywhere (x_x_everywhere) — this is the opposite: something that should be there is nowhere to be found.",
    "whisper_and_goosebumps":  "THAT LINE THAT HITS EVERY TIME: Someone whispering a specific phrase or lyric that gives goosebumps — the one line that never stops landing. E.g. the specific phrase in a song.",
    "two_guys_on_a_bus":       "QUIET CONSPIRATORIAL PLANNING: Two people leaning in together, whispering — secret scheming or quiet mutual agreement away from everyone else. E.g. two coworkers quietly agreeing to push back on a bad decision together. NOT one person's solo scheming (circuit_plan) — this specifically requires two people whispering together.",
    "x_x_everywhere":          "ONCE YOU SEE IT, YOU CAN'T UNSEE IT: Buzz Lightyear — 'X, X everywhere' — noticing a pattern that then seems to appear inescapably everywhere. E.g. noticing one typo and then seeing typos everywhere. NOT urgently searching for something missing (where_monkey) — this is the opposite: something unwanted keeps appearing.",
    "you_guys_are_getting_paid": "DISCOVERING EVERYONE ELSE GOT SOMETHING: Tobey Maguire's surprised face — 'you guys are getting paid?' — realizing everyone else had access to a benefit, bonus, or perk you didn't know about. E.g. finding out the whole team got extra time off you weren't told about. NOT shock that someone else is MISSING something common (megamind_no_bitches) — this is shock that everyone else secretly HAD something you didn't.",
    "a_train_hitting_a_school_bus": "UNSTOPPABLE VISIBLE DISASTER: A train about to hit a bus stuck on the tracks — a disaster you can clearly see coming and are powerless to stop. E.g. watching a project deadline collide with an obviously insufficient timeline, brace-for-impact energy. NOT overstated language for something actually trivial (marked_safe_from) — this is a real, serious disaster.",
    "i_m_the_captain_now":     "HOSTILE TAKEOVER: 'Look at me. I am the captain now' — a dead-calm, unsettling declaration of a sudden change in who's in control, seizing ownership of a role someone else was running. E.g. a new hire calmly announcing they're the one reviewing everyone's PRs now. NOT a goofy self-congratulatory win (floss_dance) or pure unbridled hype (party_parrot).",
    "i_bet_he_s_thinking_about_other_women": "REVEALING THE REAL THOUGHT BUBBLE: A person smiling with a visible thought bubble exposing what they're ACTUALLY thinking about, contradicting what they claim. E.g. someone saying they're 'fully focused' while visibly thinking about lunch. NOT your own unspoken internal narration (they_don_t_know) — this is a visual reveal of someone ELSE's contradicting thoughts.",
    "blank_nut_button":        "COMPULSIVE BUTTON-MASHING: Frantically, repeatedly pressing a big red button — compulsively doing something you know you shouldn't, unable to stop. E.g. compulsively refreshing a pull request.",
    "george_bush_9_11":        "THE MOMENT EVERYTHING CHANGED: 'And then the towers fell' — a specific, date-stamped moment after which everything was different, before/after framing. E.g. 'and then the outage happened' as the dividing line for a whole quarter's plans. NOT revealing something was secretly true all along (always_has_been) — this is a real dividing event, not a hidden-truth reveal.",
    "0_days_without_lenny_simpsons": "SAFETY COUNTER RESET AGAIN: A safety counter reset back to 0 — something went wrong again, and the streak of avoiding it just ended. E.g. '0 days without a merge conflict,' resetting yet again. NOT weary resignation at a recurring bad situation (ah_shit_here_we_go_again) — this is specifically a numeric streak resetting to zero.",
    "trump_bill_signing":      "THEATRICAL OFFICIAL DECREE: Dramatically signing a document at a desk — an exaggeratedly formal, theatrical declaration that something is now official. E.g. dramatically 'signing off' on a decision that didn't need nearly this much ceremony.",
    "anime_girl_hiding_from_terminator": "HIDING FROM SOMETHING ACTIVELY HUNTING YOU: Hiding behind a pole or object from an approaching threat — genuine dread of something dangerous closing in. E.g. hiding from a manager who's looking for whoever broke the build. NOT shielding someone ELSE from danger (soldier_protecting_sleeping_child) — this is your own self-preservation.",
    "bugs_bunny_communist":    "IRONIC CHAOTIC SOLUTION: Bugs Bunny in a Soviet hat — 'allow me to introduce some communism' — proposing an ironic, chaotic-neutral, collectivist fix to a problem. E.g. jokingly proposing everyone just shares one login instead of fixing permissions properly. NOT sincerely proposing a bad idea as if it's genius (baburao) — this is a knowingly ironic joke, not overconfident wrongness.",
    "say_the_line_bart_simpsons": "CROWD DEMANDS THE CATCHPHRASE: 'Say the line, Bart!' — a crowd or group demanding someone perform their predictable, expected line or move on cue. E.g. the team demanding the same joke or comment someone always makes in stand-up. NOT general craving for more of something (y_all_got_any_more_of_that) — this demands one specific, predictable line.",
    "megamind_no_bitches":     "SHOCKED AT ZERO: 'No bitches?' — genuine disbelief that someone has none of a thing everyone else obviously has; the shock IS the joke. E.g. someone admitting they've never seen a hit movie everyone's watched. NOT watching from outside as an excluded observer (megamind_peeking).",
    "megamind_peeking":        "EXCLUDED PEEKING OBSERVER: Peering in through a tiny window or gap at something happening without you — outside looking in, not part of it. E.g. watching your friend group's plans unfold in a group chat you got removed from. NOT shock at someone lacking a thing (megamind_no_bitches), NOT lurking with envy behind a curtain (squidward_window).",
    "roll_safe_think_about_it": "CLEVER-SOUNDING TERRIBLE LOGIC: Tapping your temple — 'can't X if you never Y'; sounds like a galaxy-brain hack but is actually bad logic used to dodge a real problem. E.g. 'can't fail the test if you never take it,' or 'can't get roasted in code review if you never push code.' NOT a technically-true-but-wrong answer someone else gives you (well_yes_but_actually_no).",
    "theyre_the_same_picture": "FALSELY CLAIMED IDENTICAL: Holding up two photos that are actually the same, insisting anyone who distinguishes them is wrong. E.g. two job postings with wildly different titles but identical responsibilities. NOT confidently mislabeling one single thing (is_this_a_pigeon) — this requires two things being falsely claimed identical.",
    "third_world_skeptical_kid": "SUSPICIOUS OF SOMETHING TOO CONVENIENT: A skeptical raised eyebrow at a claim that sounds implausibly convenient or too good to be true. E.g. side-eyeing a 'quick 5-minute fix' estimate. NOT genuine startled noticing (the_rock_driving) — this is doubt, not surprise.",
    "this_is_where_i_d_put_my_trophy_if_i_had_one": "EMPTY SPACE FOR SOMETHING NEVER EARNED: An empty shelf or display case — 'this is where I'd put X, if I had one' — wanting something you've never managed to get. E.g. an empty spot on the resume for an award you never won. NOT actively chasing something still attainable (running_away_balloon) — this is resigned acceptance of never having earned it.",
    "aj_styles_undertaker":    "LEGENDARY UNEXPECTED CONFRONTATION: Two legendary rivals meeting unexpectedly — a confrontation between two giants from completely different worlds. E.g. two completely unrelated problems colliding at the worst possible time. NOT rivals finding unexpected agreement (epic_handshake) — this is an unexpected clash, not common ground.",
    "grant_gustin_over_grave": "UNBOTHERED ABOUT IMPENDING DOOM: Cheerfully posing over your own grave — surprisingly at peace with a terrible, doom-laden outcome. E.g. calmly accepting a project is doomed while still smiling for the retro slide. NOT active calm composure while still handling an ongoing crisis (dhoni_calm) — this is cheerful acceptance of an already-lost cause.",
    "drake_blank":             "BLANK TWO-PANEL COMPARISON: The Drake pose without preset labels — a blank canvas version of drake's reject-then-approve format for a fully custom two-option comparison. Same emotional shape as drake; use when the specific pairing doesn't fit drake's existing preset framing.",
    "mother_ignoring_kid_drowning_in_a_pool": "DANGEROUSLY DISTRACTED BY SOMETHING ELSE: Completely absorbed in one thing (a phone call) while something urgent unfolds right next to you, unnoticed. E.g. scrolling social media while a production alert quietly piles up, oblivious to the urgency. NOT a casual conversation happening during the crisis (empire_state_climbers) — this is silent, oblivious distraction, not chatting through it.",
    "scientist_myself":        "UNEARNED INSIDER CLAIM: 'I'm something of a scientist myself' — claiming insider expertise or relatable status in something you're really not qualified in. E.g. confidently weighing in on a technical decision outside your actual expertise.",
    "empire_state_climbers":   "CASUAL CHAT MID-CRISIS: Two people having a totally unrelated, relaxed side conversation while climbing toward a high-stakes crisis. E.g. calmly discussing lunch plans in the middle of an active production incident. NOT silent, oblivious distraction by something unrelated (mother_ignoring_kid_drowning_in_a_pool) — this is an active conversation, not silence.",
    "shut_up_and_take_my_money": "INSTANT MUST-HAVE ENERGY: Fry from Futurama throwing money at the screen — wanting something so badly you'd pay anything for it immediately. E.g. seeing a tool that finally fixes your exact workflow problem and wanting it instantly. NOT craving more of something already loved (y_all_got_any_more_of_that) — this is instant desire for something brand new.",

    # --- New 2024-2026 templates ---
    "chill_guy":                "UNBOTHERED PROTAGONIST: Responding to stress, chaos, or high expectations by simply not caring — 'just a chill guy who lowkey doesn't gaf.' The nonchalance IS the punchline; NOT for hiding pain behind a smile (hide_the_pain_harold) or denial amid literal disaster (this_is_fine).",
    "mr_incredible_uncanny":    "VIBE DETERIORATION 2-PANEL: The same person before vs after learning or experiencing something horrifying — normal face labeled with the fine situation, cursed distorted face labeled with the nightmare version. NOT a strength/quality comparison of external things (buff_doge_vs_cheems) and NOT a three-beat panic sequence (panik_kalm_panik).",
    "midwit_bell_curve":        "HORSESHOE WISDOM: The simpleton (left) and the enlightened sage (right) say the SAME simple thing, while the anxious midwit in the middle overcomplicates it. Requires the two extremes agreeing against the middle; NOT a ranked worst-to-best ladder (expanding_brain).",
    "math_lady":                "FRANTIC MENTAL MATH: Actively trying to calculate, decode, or figure something out in real time while visibly lost — floating equations energy. For effortful live confusion; NOT skeptical squinting at a claim (futurama_fry).",
    "kiss_cam_caught":          "BUSTED ON THE JUMBOTRON: Two things or people caught together in the most public way possible, mid-flinch, trying to hide too late. For exposed secrets, guilty pairings, and incompatible things discovered together; NOT for general embarrassment or solo awkwardness (monkey_puppet).",
    "turkish_shooter":          "EFFORTLESS PRO: Casually achieving with zero equipment, prep, or visible effort what everyone else needs full gear and sweat for — hand-in-pocket mastery. For minimal-effort excellence and 'built different' calm. NOT just a nonchalant attitude with no real achievement (chill_guy) — this requires actually accomplishing something impressive.",
    "well_yes_but_actually_no": "TECHNICALLY-TRUE REVERSAL: Something that is technically correct yet completely wrong in practice or spirit — the baked-in 'Well yes, but actually no' is the answer. Only fill the claim being answered; NOT for corrections mid-sentence (batman_slapping_robin).",
    "ah_shit_here_we_go_again": "DREADED RERUN: A familiar bad situation starting over yet again, met with weary resignation instead of shock — you have been here before and you know exactly how this ends. NOT for first-time consequences (surprised_pikachu) and NOT for escalating panic (panik_kalm_panik).",
    "sad_hamster":              "PATHETIC PLEADING EYES: Feeling small, rejected, or pitiful and milking it for sympathy — theatrical puppy-dog-eyes self-pity over something minor. For cute performative sadness; NOT stoic silent disappointment (disappointed_black_guy) — this is theatrical and attention-seeking, not quietly knowing.",

    # --- Indian templates ---
    "baburao":          "CONFIDENTLY WRONG JUGAAD FIX: Baburao Apte (Paresh Rawal) from Hera Pheri — delivering an absurd, overconfident 'solution' as if it's genius, when it's clearly a terrible fix. E.g. proposing to 'just restart it' as the confident fix to a complex bug. NOT calm scheming (circuit_plan) — this is loud overconfidence in a bad idea.",
    "raju_hera_pheri":  "DESI SWAGGER, UNBOTHERED CONFIDENCE: Raju (Akshay Kumar) in his colourful shirt — cool, stylish, unbothered energy walking into any situation. E.g. strolling into a chaotic meeting completely unfazed, 'main hoon na' confidence. NOT calm composure specifically under active pressure (dhoni_calm) and NOT the generic Western nonchalance of not caring (chill_guy) — this is stylish swagger, not stoicism.",
    "srk_ddlj":         "JUST-IN-TIME DRAMATIC REUNION: Shah Rukh Khan and Kajol's iconic train-platform reach — barely making it in time, a last-minute dramatically-timed catch or reunion. E.g. submitting a form seconds before the deadline.",
    "dhoni_calm":       "ICE-COLD UNDER PRESSURE: MS Dhoni's legendary calm — completely unbothered composure while everyone else panics under extreme pressure. E.g. calmly debugging a live outage while the whole team is panicking around you. NOT cheerful acceptance of an already-lost cause (grant_gustin_over_grave) — this is active composure while still in the fight.",
    "circuit_plan":     "CALM SCHEMING JUGAAD: Circuit (Arshad Warsi) on the phone, confidently executing a dubious plan — calm, scheming problem-solving with zero real qualifications. E.g. quietly plotting an unconventional workaround instead of the 'proper' fix. NOT loud overconfident wrongness (baburao) — this is calm scheming, not blustering.",
    "jethalal_panic":   "ESCALATING 4-PANEL DREAD: Jethalal — mounting panic across four panels as the consequences of getting caught sink in. E.g. slowly realizing your mistake is about to be discovered by your manager, panel by panel. NOT a calm-then-worse whiplash (panik_kalm_panik) — this is pure escalating dread with no calming middle beat, and NOT slowly doing the dumb thing yourself (clown_applying_makeup) — this is fear of being caught, not self-sabotage.",
    "alliswel":         "FORCED POSITIVITY AMID COLLAPSE: 'All is well' — chanting fake reassurance to yourself and others as things visibly fall apart. E.g. insisting the project is 'totally on track' while the deadline quietly implodes. NOT genuine cheerful acceptance of doom (grant_gustin_over_grave) — this is anxious denial, not peace.",
    "mogambo_khush":    "VILLAIN SATISFACTION WHEN THE PLAN WORKS: Mogambo's sinister grin — evil satisfaction when your plan succeeds, when karma hits, or when you were right all along. E.g. smiling when the thing you warned everyone about finally happens. NOT quiet smug satisfaction at someone ELSE's unrelated misfortune (disaster_girl) — this is satisfaction at YOUR OWN plan or prediction succeeding.",
    "sholay_gabbar":    "MENACING ACCOUNTABILITY DEMAND: Gabbar Singh — 'Kitne aadmi the' — demanding accountability for a failure with real menace. E.g. sternly asking who forgot to run the tests before the broken deploy.",

    # --- Growth Phase G — GIF templates (animated) ---
    "party_parrot":     "PURE HYPE CELEBRATION: A bobbing rainbow parrot losing its mind with excitement — unbridled, uncomplicated hype with zero nuance. E.g. the whole team losing it when the deploy finally goes green. NOT a goofy deliberate victory dance (floss_dance) — this is pure hype, not an ironic performance.",
    "floss_dance":      "GOOFY VICTORY LAP: An exaggerated, silly little dance — showing off or celebrating a small win in a deliberately dorky, over-the-top way. E.g. smugly flossing after fixing a bug nobody else could. NOT for genuine unfiltered hype (party_parrot) or a smug comparison to someone else (drake).",
    "spinning_dancer":  "SAME THING, OPPOSITE PERCEPTIONS: A silhouette that famously appears to spin either direction depending on who's looking at it. Use when two people staring at the exact same situation walk away with completely different, equally confident readings of it — there's no objectively right side. NOT simple disagreement with a clear right/wrong (woman_yelling_at_cat) or two things that are secretly identical (theyre_the_same_picture).",
    # --- Trend pipeline additions (review before merging) ---
    "bernie_i_am_once_again_asking_for_your_support": "RELUCTANT RE-ENGAGEMENT: A weary, resigned admission that you are forced to repeat a request, question, or task that has already been ignored or failed previously; conveys a sense of 'here we go again' exhaustion. E.g. once again asking teammates to write tests for their PRs. NOT for a sudden realization of a mistake (surprised_pikachu), a plan backfiring (grus_plan), or a simple preference (drake).",
    "yo_dawg_heard_you": "RECURSIVE NESTING: 'Yo dawg, I heard you like X, so I put an X in your X' — the same kind of thing embedded inside itself, one layer deep. E.g. a test suite that needs its own test suite. NOT a repeated failed attempt (bernie_i_am_once_again_asking_for_your_support) or a multi-step plan (grus_plan).",
    "grim_reaper_knocking_door": "CASUAL MENACE, NEXT VICTIM: A bloody trail out of the last door, then a calm, polite knock on the next one — moving on to repeat something bad with total composure, like nothing just happened. E.g. calmly opening a new incident channel right after the last outage's retro. NOT for sitting inside ongoing chaos and denying it (this_is_fine) or a plan backfiring on its own author (grus_plan).",
    "c_mon_do_something": "SILENT ACCUSATORY POINTING: A crude, masked, deadpan figure stands off to the side pointing wordlessly at a specific action or event just offscreen — no argument, no dialogue, just damning silence. E.g. calling out a coworker who reopened the same bug three sprints in a row. NOT for two people arguing (woman_yelling_at_cat) and NOT for a generic shocked reaction (surprised_pikachu).",

    # --- Trend pipeline additions ---
    "bernie_sanders_once_again_asking": "PROGRESSIVE ZOOM-OUT REVEAL: A single subject shown in three escalating panels that start with a clear, in-focus close-up and end with them becoming a tiny, blurry, almost unrecognizable speck in the background, used to mock a situation that starts with high confidence and ends in total irrelevance or lost context. NOT for a simple two-step rephrase (tuxedo_winnie_the_pooh) or a four-step enlightenment ladder (expanding_brain), and NOT for a comparison of two distinct external versions of the same thing (buff_doge_vs_cheems).",
    "bad_luck_brian": "MILDLY UNCOMFORTABLE SMILE: A forced, awkward grin at a situation that is slightly off or mildly disappointing, projecting 'I'm fine with this' while clearly not being okay with it. NOT for genuine happiness or excitement (chill_guy, leonardo_dicaprio_cheers) and NOT for a full-blown disaster denial (this_is_fine).",
    "a_second_plane_has_just_hit": "WHISPERED CONFESSION: A secretive, intimate, or conspiratorial piece of information being passed directly into someone's ear while the recipient maintains a deadpan, unimpressed, or slightly disturbed expression. NOT for a loud public argument (woman_yelling_at_cat), a one-sided debate (change_my_mind), or a simple comparison (drake).",
    "look_at_me": "SNEAKY ASK: A wide-eyed, intense stare directly at the viewer while a hand is held up in a subtle 'come closer' or 'whisper this' gesture, used to share a secret, a suspicious rumor, or a forbidden piece of information. NOT for general surprise (surprised_pikachu) or a calm, dismissive argument (woman_yelling_at_cat).",

}


def _build_template_catalog(template_ids: list[str]) -> dict:
    """
    Compact format — w = when to use, b = list of box label names.
    Omitting full box descriptions saves ~50% tokens vs the verbose format.
    """
    catalog: dict[str, dict] = {}
    for tid in template_ids:
        config = get_config(tid)
        boxes = config.box_descriptions or DEFAULT_BOX_DESCRIPTIONS
        catalog[tid] = {
            "w": USE_WHEN.get(tid, "general meme with top and bottom text"),
            "b": list(boxes.keys()),
        }
    return catalog


def _pick_schema(template_ids: list[str]) -> dict:
    """The JSON schema for one pick out of `template_ids`, in the form
    Groq's strict structured outputs take: every property required, nothing
    extra allowed. A reply held to it is always well-formed JSON, with a
    template_id from the prompt and captions only in boxes the candidates
    have.

    The captions are a list of {"box", "caption"} entries rather than an
    object keyed by box label. Strict mode has no way to describe an object
    holding only some of a known set of keys, and Groq refuses an anyOf
    whose entries share a key, which box labels do across templates
    (keyset_required_overlap, 2026-10-11). _SECOND_MODEL_TEMPLATE asks for
    the same list and _finalize_result turns it back into the usual object.

    The schema does not tie a template to its own boxes; _finalize_result
    still checks that. It asks for no reasoning either: Groq counts the
    schema as input on every request (443 more prompt tokens than the
    prompt alone, 2026-10-11), and nothing downstream reads a pick's
    reasoning."""
    boxes = list(dict.fromkeys(box.label for tid in template_ids for box in get_config(tid).text_boxes))
    return {
        "type": "object",
        "properties": {
            "template_id": {"type": "string", "enum": list(template_ids)},
            "texts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "box": {"type": "string", "enum": boxes},
                        "caption": {"type": "string"},
                    },
                    "required": ["box", "caption"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["template_id", "texts"],
        "additionalProperties": False,
    }


def _captions_by_box(entries: list) -> dict:
    """Captions written as a list of {"box", "caption"} entries (the shape
    _pick_schema allows), as the object keyed by box label everything
    downstream expects. Entries of any other shape are left out."""
    return {
        entry["box"]: entry["caption"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("box"), str) and "caption" in entry
    }


def _normalize_llm_response(data, known_ids: set[str]) -> dict:
    """
    Handle common LLM JSON format deviations:
    1. Already correct: {"template_id": "...", "texts": {...}}
    2. Wrapped by template_id: {"drake": {"texts": {...}, "reasoning": "..."}}
    3. Field name aliases: {"id": "...", "captions": {...}}
    4. Wrapped in a single-element array despite explicit instructions not
       to (Groq occasionally returns `[{...}]` instead of `{...}`), which
       crashed `.items()` below with an unhandled AttributeError before
       this guard existed. Raising
       ValueError here (rather than letting the AttributeError/TypeError
       propagate) is what lets the caller's existing except clause treat
       this exactly like any other malformed response — retry, then the
       hard fallback — instead of a raw 500.
    """
    if isinstance(data, list):
        if len(data) == 1 and isinstance(data[0], dict):
            data = data[0]
        else:
            raise ValueError(f"Expected a JSON object, got a {len(data)}-item list")
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object, got {type(data).__name__}")

    if "template_id" in data and "texts" in data:
        return data

    for key, value in data.items():
        if isinstance(value, dict) and "texts" in value:
            return {
                "template_id": key,
                "texts": value["texts"],
                "reasoning": value.get("reasoning", ""),
            }

    normalized: dict = {}
    for alias in ("template_id", "id", "meme_id", "template", "meme"):
        if alias in data:
            normalized["template_id"] = data[alias]
            break
    for alias in ("texts", "captions", "text_boxes", "boxes", "labels", "caption"):
        if alias in data:
            normalized["texts"] = data[alias]
            break
    if normalized.get("template_id") and normalized.get("texts"):
        normalized["reasoning"] = data.get("reasoning", data.get("reason", ""))
        return normalized

    return data


def _normalize_texts_to_box_labels(texts: dict, template_id: str) -> dict[str, str]:
    """Maps caption keys onto the resolved template's real box labels,
    case-insensitively. Both prompts list each template's exact box labels
    (_build_template_catalog's "b" field), and a model has still produced
    plausible-but-wrong-case keys (e.g. "BUTTON_1" instead of "button_1")
    often enough to be worth salvaging here rather than discarding a
    perfectly good caption and re-rolling.

    Returns {} when NONE of the keys match any real label even
    case-insensitively (e.g. the literal "BOX_LABEL" placeholder some
    responses echo back) — that's not normalizable content, it's a miss,
    and the caller treats an empty result as a failed attempt so it never
    reaches compose_meme() (which would just silently render nothing for
    every box: _draw_text_in_box skips any text that's blank/missing)."""
    real_labels = [box.label for box in get_config(template_id).text_boxes]
    label_by_lower = {label.lower(): label for label in real_labels}
    normalized: dict[str, str] = {}
    for key, value in texts.items():
        if not isinstance(value, str) or not value.strip():
            continue
        real_label = label_by_lower.get(str(key).lower())
        if real_label:
            normalized[real_label] = value
    return normalized


def _build_retry_prompt(user_message: str, template_ids: list[str], captions_as_list: bool = False) -> str:
    """The strict prompt sent when the first attempt's reply could not be
    used. It carries the same catalog as the first attempt, every candidate
    with its "when to use" text and its box labels, so the retry is the same
    task asked more bluntly. It leaves out the few-shot examples and the
    taste and recency nudges, and is sent at a low temperature.

    captions_as_list is for the second model, whose reply is held to
    _pick_schema: the same prompt, asking for the captions in the shape that
    schema allows.

    It used to list only the first fourteen candidates, all of them core
    templates, with box labels and no descriptions. On the 2026-10-10 eval
    run the sixteen slow cases, which by their timing had been rate limited
    and answered from that prompt, were right three times: the fitting
    template was usually not on the list at all."""
    template = _SECOND_MODEL_TEMPLATE if captions_as_list else _RETRY_TEMPLATE
    return template.format(
        user_message=user_message,
        template_catalog=json.dumps(_build_template_catalog(template_ids), indent=2),
    )


def _format_few_shot(examples: list[dict]) -> str:
    if not examples:
        return ""
    lines = ["Here are examples of how similar messages were handled:\n"]
    for ex in examples:
        lines.append(
            f'  User: "{ex["user_message"]}"\n'
            f'  → template_id: "{ex["template_id"]}", texts: {json.dumps(ex["texts"])}\n'
        )
    return "\n".join(lines) + "\n\n"


_SYSTEM_TEMPLATE = """\
You are MemeGPT. Pick the best meme template and write captions for the user's message.

Catalog format: each key is a template_id. "w" = when to use it. "b" = box label names \
(use these exact labels in your "texts" output).

{few_shot_block}{avoid_block}{humor_block}{lexicon_block}Templates:
{template_catalog}

Respond with ONLY valid JSON — no markdown, no explanation:
{{
  "template_id": "<id from catalog>",
  "texts": {{"<box_label>": "<caption>"}},
  "reasoning": "<one sentence why>"
}}

Rules: use only template_ids and box labels listed above; captions under 80 chars; be funny.\
"""

_RETRY_TEMPLATE = """\
You are a JSON API. The user said: "{user_message}"

Pick the ONE template below that best fits what the user said. Each key is a
template_id. "w" = when to use it. "b" = its box labels: use those exact
labels as the keys in "texts" — do not invent your own key names or change
their case.
{template_catalog}

Return ONLY this exact JSON shape, nothing else:
{{"template_id": "<id from above>", "texts": {{"<real box label>": "<caption>"}}, "reasoning": "WHY"}}

Output raw JSON only — no markdown, no explanation.\
"""

# _RETRY_TEMPLATE with the captions as a list and no reasoning, the shape
# _pick_schema allows.
_SECOND_MODEL_TEMPLATE = """\
You are a JSON API. The user said: "{user_message}"

Pick the ONE template below that best fits what the user said. Each key is a
template_id. "w" = when to use it. "b" = its box labels: write one caption
for each of them, and use those exact labels as "box" — do not invent your
own names or change their case.
{template_catalog}

Return ONLY this exact JSON shape, nothing else:
{{"template_id": "<id from above>", "texts": [{{"box": "<real box label>", "caption": "<caption>"}}]}}

Output raw JSON only — no markdown, no explanation.\
"""


# What the router itself records on a pick. A reply naming them is ignored.
_ROUTER_OWNED_FIELDS = ("prompt_used", "model_used")


def _finalize_result(data: dict, known_id_set: set[str], *, prompt: str, model: str) -> IntentResponse:
    """Shared validation for all three parse attempts: a real, known
    template_id AND at least one caption that actually matches one of that
    template's real box labels. Raises ValueError on either failure so
    every call site's existing except clause treats it exactly like a JSON
    parse failure — retry, then the hard fallback — rather than silently
    returning a response that would render as a blank meme (see
    _normalize_texts_to_box_labels).

    prompt ("full" or "retry") and model ("primary" or "second") say which
    attempt this was. They are kept on the pick and written to the log."""
    fields = {k: v for k, v in data.items() if k not in _ROUTER_OWNED_FIELDS}
    if isinstance(fields.get("texts"), list):
        fields["texts"] = _captions_by_box(fields["texts"])
    result = IntentResponse(**fields)
    if result.template_id not in known_id_set:
        raise ValueError(f"Hallucinated template_id: {result.template_id}")
    normalized_texts = _normalize_texts_to_box_labels(result.texts, result.template_id)
    if not normalized_texts:
        raise ValueError(
            f"No usable captions for {result.template_id}'s box labels: {result.texts}"
        )
    telemetry.record_router_pick(prompt, model, result.template_id)
    return result.model_copy(update={"texts": normalized_texts, "prompt_used": prompt, "model_used": model})


_OVERALL_TIMEOUT_SECONDS = 45.0

# A rate-limit wait has to end this long before the ceiling above, so the
# attempt that follows it still has time to answer. The full prompt took 1.3
# to 2.3 seconds to answer on the 2026-10-10 eval run.
_ANSWER_ALLOWANCE_SECONDS = 5.0

# Every hard fallback below tags its reasoning with this prefix, and
# is_fallback() is how everything downstream (the SSE done event, the deploy
# smoke test) tells a canned meme from a routed one.
FALLBACK_REASONING_PREFIX = "Fallback:"


# The hard fallback's reasoning when the primary model is out of its daily
# budget. The caller shows the daily-budget notice for this one instead of
# rendering the canned meme (routers/chat.py).
DAILY_BUDGET_FALLBACK_REASONING = f"{FALLBACK_REASONING_PREFIX} daily model budget used up"


def is_fallback(intent: IntentResponse) -> bool:
    return (intent.reasoning or "").startswith(FALLBACK_REASONING_PREFIX)


def is_daily_budget_fallback(intent: IntentResponse) -> bool:
    return intent.reasoning == DAILY_BUDGET_FALLBACK_REASONING


# The reasoning when the provider's per-minute limit asked for a wait that
# would have run past this request's time limit. The caller shows the busy
# notice for this one instead of rendering anything (routers/chat.py).
BUSY_FALLBACK_REASONING = f"{FALLBACK_REASONING_PREFIX} rate limited with no time left to wait"


def is_busy_fallback(intent: IntentResponse) -> bool:
    return intent.reasoning == BUSY_FALLBACK_REASONING


def _canned(user_message: str, reasoning: str) -> IntentResponse:
    return IntentResponse(
        template_id="hide_the_pain_harold",
        texts={
            "top_text": user_message[:60] if len(user_message) <= 60 else user_message[:57] + "...",
            "bottom_text": "This is fine.",
        },
        reasoning=reasoning,
    )


def _hard_fallback(user_message: str, why: str) -> IntentResponse:
    """The canned meme every failed path ends in. If the primary model is
    out for the day, that is the reason given, whatever the last attempt
    happened to fail on: a second model that also could not answer is only
    being asked because the first one has no budget left."""
    telemetry.record_hard_fallback_hit()
    reasoning = f"{FALLBACK_REASONING_PREFIX} {why}"
    if daily_limit_active(get_settings().groq_model):
        reasoning = DAILY_BUDGET_FALLBACK_REASONING
    return _canned(user_message, reasoning)


def _busy_fallback(user_message: str, retry_after: float) -> IntentResponse:
    """Not a pick and not meant to be rendered: a per-minute limit could not
    be waited out in the time this request has. It has the shape of a pick
    only so parse_intent() keeps its promise never to raise."""
    telemetry.record_router_busy(retry_after)
    return _canned(user_message, BUSY_FALLBACK_REASONING)


async def parse_intent(
    user_message: str,
    avoid_templates: list[str] | None = None,
    loved_templates: list[str] | None = None,
    hated_templates: list[str] | None = None,
    lexicon: list[str] | None = None,
    exclude_templates: list[str] | None = None,
) -> IntentResponse:
    """
    Route a user message to the best meme template + captions.

    avoid_templates: list of recently used template IDs in this conversation —
    injected into the prompt to prevent repetition.

    exclude_templates: template IDs that must not be picked. Unlike
    avoid_templates, which only asks the model nicely, these are removed
    from the catalog every attempt sees and from the set a pick is validated
    against. The hard fallbacks at the bottom are the one path that can
    still return an excluded template; a caller that cannot accept that has
    to check the result (routers/chat.py does, for a second take on a moment).

    loved_templates / hated_templates: Growth Phase C humor profile — an
    anon user's aggregate feedback history (db.fetch_humor_profile), a light
    nudge rather than a hard rule. None/empty when there's no anon id, no
    DATABASE_URL, or not enough feedback yet to be confident.

    lexicon: Growth Phase C opt-in Lore lexicon — short extracted phrases
    (names/nicknames/running jokes) for this anon user, used for callback
    humor only if genuinely relevant. Only ever reaches the prompt through
    this instruction channel, never through user_message/situation text.

    Bounded to _OVERALL_TIMEOUT_SECONDS total — the attempts inside
    _parse_intent_inner() each carry their own per-call timeout, but slow
    replies can add up with zero events reaching the caller. A hang with no
    fallback is strictly worse than the hard fallback below arriving a
    little late, so this outer boundary guarantees SOME response within a
    fixed ceiling.

    The same ceiling is what a rate limit is waited against. A per-minute
    limit is waited out for as long as the provider says and the same prompt
    is sent again; the pick never moves to the retry prompt or the second
    model because of it. If a wait would not leave time to answer before
    the ceiling, the result is the busy fallback (is_busy_fallback), which
    the caller reports instead of rendering.
    """
    wait_until = time.monotonic() + _OVERALL_TIMEOUT_SECONDS - _ANSWER_ALLOWANCE_SECONDS
    try:
        return await asyncio.wait_for(
            _parse_intent_inner(
                user_message, avoid_templates, loved_templates, hated_templates, lexicon,
                exclude_templates, wait_until=wait_until,
            ),
            timeout=_OVERALL_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return _hard_fallback(user_message, "timed out before producing a result")


_RAG_N_RESULTS = 8
_EXAMPLES_N_RESULTS = 3
_PROMPT_ID_CAP = 25


async def resolve_prompt_template_ids(user_message: str, known_id_set: set[str]) -> list[str]:
    """The RAG candidate-set resolution step: core templates (always
    guaranteed in the prompt) plus the most semantically relevant RAG
    matches, capped at _PROMPT_ID_CAP total.

    Extracted out of _parse_intent_inner so scripts/eval_template_matching.py
    can call the exact same live logic instead of hand-copying it the way
    scripts/eval_intent_models.py does — otherwise an eval script tests a
    frozen snapshot that silently drifts from reality the moment these
    parameters change (which is the entire point of the RAG-tuning phase
    this function was extracted for).

    query_similar_memes is sync (ChromaDB's EmbeddingFunction protocol
    requires it) and, with Gemini configured, makes a real network call —
    run in a thread so a slow/stalled Gemini round-trip doesn't block the
    event loop for other concurrent requests being served by this process.
    """
    rag_results = await asyncio.to_thread(query_similar_memes, user_message, n_results=_RAG_N_RESULTS)
    rag_ids = [r["id"] for r in rag_results if r.get("id") in known_id_set]

    # Core templates always come first (guaranteed in prompt); unique RAG extras appended after.
    # Cap at 25 — 70b handles ~25 compact JSON entries well within its context window.
    core_set = set(_CORE_TEMPLATE_IDS)
    extra_rag = [id for id in rag_ids if id not in core_set]
    return (_CORE_TEMPLATE_IDS + extra_rag)[:_PROMPT_ID_CAP]


async def _parse_intent_inner(
    user_message: str,
    avoid_templates: list[str] | None = None,
    loved_templates: list[str] | None = None,
    hated_templates: list[str] | None = None,
    lexicon: list[str] | None = None,
    exclude_templates: list[str] | None = None,
    wait_until: float | None = None,
) -> IntentResponse:
    settings = get_settings()

    # All known IDs (used for validation only — NOT sent wholesale to the LLM)
    all_ids = list_template_ids() or _FALLBACK_TEMPLATES
    excluded = set(exclude_templates or [])
    known_id_set = set(all_ids) - excluded

    # Filtered again after resolution: the core templates are always added
    # to the prompt regardless of known_id_set.
    prompt_ids = [
        tid for tid in await resolve_prompt_template_ids(user_message, known_id_set)
        if tid not in excluded
    ]
    template_ids = prompt_ids  # used in retry prompt below
    catalog = _build_template_catalog(prompt_ids)

    examples = await asyncio.to_thread(get_similar_examples, user_message, n_results=_EXAMPLES_N_RESULTS)
    few_shot_block = _format_few_shot(examples)

    avoid_block = ""
    if avoid_templates:
        avoid_block = (
            f"IMPORTANT — DO NOT repeat these recently used templates: "
            f"{', '.join(avoid_templates)}. Pick something different and fresh.\n\n"
        )

    humor_block = ""
    if loved_templates or hated_templates:
        bits = []
        if loved_templates:
            bits.append(f"tends to enjoy {', '.join(loved_templates)}-style templates")
        if hated_templates:
            bits.append(f"tends to dislike {', '.join(hated_templates)}")
        humor_block = f"This user's taste — {'; '.join(bits)}. A light nudge, never a hard rule.\n\n"

    lexicon_block = ""
    if lexicon:
        lexicon_block = (
            f"This group's recurring names/running jokes — use for a callback only "
            f"if genuinely relevant, never force it: {', '.join(lexicon)}.\n\n"
        )

    system_prompt = _SYSTEM_TEMPLATE.format(
        template_catalog=json.dumps(catalog, indent=2),
        few_shot_block=few_shot_block,
        avoid_block=avoid_block,
        humor_block=humor_block,
        lexicon_block=lexicon_block,
    )

    retry_prompt = _build_retry_prompt(user_message, template_ids)

    # Resilience follow-up: Groq's rate limits are per-model (confirmed
    # live — separate RPM/RPD/TPM/TPD per model, not a shared pool), so a
    # second model is a genuine fallback rather than a no-op. Only
    # meaningful when actually running Groq with a distinct fallback model
    # configured — Ollama-only local dev has no equivalent concept.
    has_fallback_model = bool(
        settings.llm_provider == "groq"
        and settings.groq_api_key
        and settings.groq_fallback_model
        and settings.groq_fallback_model != settings.groq_model
    )
    # A primary model that is out for the day is not asked at all: the
    # second model has a daily budget of its own. A per-minute limit is not
    # a reason to skip it, it is waited out below.
    skip_primary = has_fallback_model and daily_limit_active(settings.groq_model)

    async def ask(model_settings, messages: list[dict], **options) -> dict:
        raw = await call_llm(client, model_settings, messages, wait_until=wait_until, **options)
        return _normalize_llm_response(json.loads(strip_markdown(raw)), known_id_set)

    unusable_reply = (
        json.JSONDecodeError, ValidationError, ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError,
    )
    retry_messages = [{"role": "user", "content": retry_prompt}]
    second_model_messages = [
        {"role": "user", "content": _build_retry_prompt(user_message, template_ids, captions_as_list=True)},
    ]

    async with httpx.AsyncClient() as client:
        try:
            if not skip_primary:
                # Attempt 1 — rich prompt with few-shot + avoid block
                try:
                    data = await ask(settings, [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_message},
                    ])
                    return _finalize_result(data, known_id_set, prompt="full", model="primary")
                except unusable_reply:
                    telemetry.record_intent_parse_failure("primary")

                # Attempt 2 — the strict prompt at low temperature, same
                # model. Only an unusable reply gets here, never a rate limit.
                try:
                    data = await ask(settings, retry_messages, temperature=0.2)
                    return _finalize_result(data, known_id_set, prompt="retry", model="primary")
                except unusable_reply:
                    telemetry.record_intent_parse_failure("retry")

            # Attempt 3 — the strict prompt again, a genuinely different Groq
            # model. Reached if attempts 1+2 both gave unusable replies, or
            # were skipped because the primary model is out for the day.
            # Its reply is held to a schema: left to write JSON freely, this
            # model had 8 of 48 replies rejected by Groq as malformed
            # (2026-10-11). The primary model's requests carry no schema.
            if has_fallback_model:
                fallback_settings = settings.model_copy(update={"groq_model": settings.groq_fallback_model})
                try:
                    data = await ask(
                        fallback_settings, second_model_messages, temperature=0.2,
                        json_schema=_pick_schema(template_ids),
                    )
                    return _finalize_result(data, known_id_set, prompt="retry", model="second")
                except unusable_reply:
                    telemetry.record_intent_parse_failure("fallback_model")
        except RateLimited as limited:
            return _busy_fallback(user_message, limited.retry_after)

    # Hard fallback — always returns something rather than 500-ing
    return _hard_fallback(user_message, "model failed to produce valid JSON on both attempts")
