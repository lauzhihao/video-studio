"""
studio/criteria_specs.py - Static, calibrated criteria specifications for TypeSafe Jev.
Adheres to strict anti-gaming principles: standards are immutable code constants,
preventing generating LLMs from adjusting rubrics to pass their own generated text.
"""

from typing import Dict, Any

# ==============================================================================
# 1. Video Script Audio & Cognitive Mechanics Probes (script_en.txt / voiceover)
# ==============================================================================

VIDEO_SCRIPT_PROBES: Dict[str, Any] = {
    "comprehension_grade_level": {
        "type": "choice",
        "instructions": (
            "What educational reading and listening level is required for an English speaker "
            "to follow the scientific explanation in `raw_script` by ear?"
        ),
        "criteria": {
            "middle_school_grade_6_to_8": (
                "Accessible to US Grades 6-8 (ages 11-14). Uses plain conversational English, "
                "short punchy sentences, and grounds complex neurobiology or psychology into relatable everyday "
                "physical metaphors and concrete body sensations."
            ),
            "high_school_grade_9_to_12": (
                "Requires US Grades 9-12 (ages 14-18). Uses formal academic terminology, abstract-noun stacks "
                "('cognitive bandwidth', 'operational protocol'), or complex abstract arguments without immediate physical metaphors."
            ),
            "undergraduate_or_higher": (
                "Requires undergraduate or graduate level knowledge in cognitive neuroscience "
                "or behavioral psychology."
            ),
        },
    },
    "auditory_cognitive_load_risk": {
        "type": "noul",
        "instructions": (
            "Does `raw_script` suffer from auditory cognitive overload (such as excessive sentence length, "
            "dense nested clauses, abstract-noun stacking, or piling 3+ evaluative adjectives onto one noun) "
            "that makes it difficult for an average listener to process through spoken audio alone?"
        ),
        "criteria": {
            "true": (
                "High auditory cognitive load: Overly dense sentence structures, abstract-noun stacks, "
                "adjective piling ('painful social trap', 'famous, awkward test'), or academic monograph cadence."
            ),
            "false": (
                "Low auditory cognitive load: Conversational oral delivery, short declarations, concrete physical verbs, "
                "and natural rhythmic pauses optimized for listening by ear."
            ),
        },
    },
    "metaphor_grounding_quality": {
        "type": "choice",
        "instructions": (
            "How does `raw_script` communicate psychological or neurobiological mechanisms to the listener?"
        ),
        "criteria": {
            "visceral_physical_metaphors": (
                "Shows mechanisms through tangible physical objects, body sensations, and concrete experiments "
                "(e.g. a slot machine lever on a phone screen, a stage spotlight overhead, a bottomless soup bowl) "
                "rather than abstract labels."
            ),
            "dry_mathematical_exposition": (
                "Explains mechanisms purely through formal equations, abstract statistical tables, or textbook definitions."
            ),
            "unexplained_academic_jargon": (
                "Relies on unexplained anatomical regions or abstract explanatory crutches ('cognitive bandwidth', "
                "'operational protocol', 'social panic') without translating them into physical actions."
            ),
        },
    },
    "conversational_tone": {
        "type": "choice",
        "instructions": (
            "What interpersonal tone and stance does the narrator adopt toward the listener in `raw_script`?"
        ),
        "criteria": {
            "empathetic_collaborative": (
                "Speaks to the listener as a sharp, direct peer ('we', 'you'), earns de-shaming through concrete "
                "experimental facts, and takes clear, unhedged positions."
            ),
            "condescending_lecturer": (
                "Speaks from a moralizing pedestal, uses vague therapy-speak ('hold space', 'own your space'), "
                "or hedges with non-committal filler ('it is important to note', 'to some extent')."
            ),
            "detached_documentary": (
                "Cold, third-person textbook recitation with no personal address or practical stakes."
            ),
        },
    },
    "ending_protocol_closure": {
        "type": "choice",
        "instructions": (
            "How does the final beat of `raw_script` conclude the video?"
        ),
        "criteria": {
            "concrete_protocol_closure": (
                "Ends on a specific, checkable physical action or environmental rule and bookends the core "
                "mechanism or rule from the title."
            ),
            "motivational_coach_uplift": (
                "Slides into generic self-help uplift or therapy-speak slogans ('take a deep breath and own your space', "
                "'embrace the journey', 'believe in yourself') instead of a concrete physical protocol."
            ),
            "unclear": (
                "Ambiguous or incomplete ending."
            ),
        },
    },
    "flesch_kincaid_readability_pass": {
        "type": "noul",
        "instructions": (
            "Does `raw_script` meet the production standard for adult conversational video essays "
            "(Flesch-Kincaid Grade 6.0 to 7.5: accessible to a middle-school vocabulary while maintaining "
            "rigorous empirical scientific mechanisms)?"
        ),
        "criteria": {
            "true": (
                "Meets standard: Highly accessible, clear spoken vocabulary, and engaging conversational pacing "
                "without dumbing down the scientific literature."
            ),
            "false": (
                "Fails standard: Either excessively dense and academic, or oversimplified into superficial self-help fluff."
            ),
        },
    },
}

# Gate thresholds for video script CI
VIDEO_SCRIPT_THRESHOLDS = {
    "target_grade": "middle_school_grade_6_to_8",
    "max_auditory_load_prob": 0.35,
    "required_metaphor_type": "visceral_physical_metaphors",
    "required_tone": "empathetic_collaborative",
    "required_ending_closure": "concrete_protocol_closure",
    "min_readability_pass_prob": 0.40,
}


# ==============================================================================
# 2. X Platform Long-form Article AI-Taste & Structural Authenticity Probes
#    (Requires upstream English distillation per Rule 0: Strict English-Only)
# ==============================================================================

X_ARTICLE_AI_TASTE_PROBES: Dict[str, Any] = {
    "contrastive_staging_reliance": {
        "type": "score",
        "instructions": {
            "question": (
                "How heavily does the prose in `article.paragraphs_en` and "
                "`metrics.contrastive_not_x_but_y_count` rely on formulaic contrastive staging "
                "('It is not X, but Y' / 'Many people mistakenly think X, yet actually Y') to introduce claims?"
            ),
            "inspect": "`article.paragraphs_en` and `metrics.contrastive_not_x_but_y_count`",
            "focus": (
                "Evaluate reliance on negative parallelisms ('not X, but Y', 'lies not in X, but in Y') "
                "and strawman refutation setups ('most people blame X, but in fact Y')."
            ),
        },
        "criteria": [
            {
                "what": "Direct, varied exposition without formulaic negative parallelism",
                "signals": [
                    "0 or 1 contrastive 'not X, but Y' frames across the entire article",
                    "Opens sections directly with concrete observations, measurements, or questions rather than refuting a generic strawman",
                ],
            },
            {
                "what": "Occasional rhetorical contrast that remains natural",
                "signals": [
                    "2 contrastive frames used selectively at major structural pivots",
                    "Varied sentence openings across sections",
                ],
            },
            {
                "what": "Heavy AI-style reliance on 'not X, but Y' and strawman refutation templates",
                "signals": [
                    "3 or more instances of 'not X, but Y' / 'lies not in X, but in Y' / 'many people think X, but actually Y'",
                    "Repeatedly frames explanations by negating a commonplace belief before unveiling a technical mechanism",
                ],
            },
        ],
    },
    "paragraph_closer_style": {
        "type": "choice",
        "instructions": {
            "question": "How do the section endings in `article.paragraph_closers_en` terminate each argument?",
            "inspect": "`article.paragraph_closers_en` and `metrics.metaphor_closer_count`",
            "focus": (
                "Examine whether sections end on specific empirical facts or on neat, "
                "self-contained metaphorical punchlines and dramatic wrap-ups."
            ),
        },
        "criteria": {
            "concrete_factual_termination": {
                "what": (
                    "Ends paragraphs directly on an empirical detail, experimental measurement, "
                    "or plain action without a dramatic metaphorical wrap-up sentence."
                ),
                "not_for": "Sections that conclude with a polished metaphor, epigram, or dramatic summary restating the thesis.",
                "examples": [
                    "Adenosine receptor occupancy remained above 50% six hours after the 200 mg caffeine dose.",
                    "In the 2009 study, the median time to reach 95% habit automaticity was 66 days, with a range from 18 to 254 days.",
                ],
            },
            "aphoristic_metaphor_punchline": {
                "what": (
                    "Repeatedly closes sections with a neat, self-contained metaphorical punchline, "
                    "epigram, or dramatic restatement designed to sound profound and tie the section up with a bow."
                ),
                "not_for": "Plain factual endings or overt moralizing self-help slogans.",
                "examples": [
                    "Every time you transfer money to a 401(k), your brain treats it no differently from mailing cash to a complete stranger.",
                    "Caffeine is not an energy generator; it is merely a piece of tape pasted over your dashboard's low-fuel warning light.",
                ],
            },
            "preachy_motivational_slogan": {
                "what": "Ends with moralizing advice, emotional lecturing, or generic self-help encouragement.",
                "not_for": "Analytical or metaphorical summaries of scientific mechanisms.",
                "examples": [
                    "Take back control of your mornings today and embrace the disciplined life you deserve.",
                    "True freedom begins the moment you conquer your own impulses.",
                ],
            },
            "unclear": {
                "what": "Mixed or ambiguous paragraph endings that do not fit any single pattern."
            },
        },
    },
    "section_cadence_symmetry": {
        "type": "choice",
        "instructions": {
            "question": (
                "Do the body sections in `article.paragraphs_en` follow an organic, asymmetric "
                "narrative flow or a repetitive assembly-line section template?"
            ),
            "inspect": "`article.paragraphs_en`",
            "focus": "Compare the internal beat-by-beat progression across consecutive H3 sections.",
        },
        "criteria": {
            "organic_asymmetric_flow": {
                "what": (
                    "Sections vary in internal structure and rhetorical entry point; some dive straight "
                    "into visual storyboard direction or raw numbers, others unpack a single methodological "
                    "caveat or failed replication in depth."
                ),
                "not_for": "Articles where 3+ consecutive sections repeat the exact same beat-by-beat textbook formula.",
                "examples": [
                    "Section 1 analyzes an fMRI voxel contrast; Section 2 critiques why an earlier avatar experiment failed to replicate; Section 3 walks through storyboard framing."
                ],
            },
            "assembly_line_template_symmetry": {
                "what": (
                    "Consecutive sections follow an almost identical multi-beat LLM outline: "
                    "opening misconception/transition -> '[Year] [University] [Scientist] conducted an experiment' "
                    "-> 'This mechanism is called [English Term]' -> 'Direct 1:1 everyday analogy'."
                ),
                "not_for": "Varied essay structures where evidence, visual direction, and caveats are interwoven non-uniformly.",
                "examples": [
                    "Section A: 1972 Stanford Marshmallow experiment -> Delayed Gratification -> saving money works the same way. "
                    "Section B: 2004 Princeton fMRI study -> Hyperbolic Discounting -> shopping works the same way. "
                    "Section C: 2009 UCL habit study -> Context-Dependent Repetition -> morning routines work the same way."
                ],
            },
            "unclear": {
                "what": "Insufficient structural signal to determine section symmetry."
            },
        },
    },
    "dramatic_modifier_inflation": {
        "type": "score",
        "instructions": {
            "question": "Rate the density of inflated dramatic modifiers and melodramatic phrasing in `article.paragraphs_en`.",
            "inspect": "`article.paragraphs_en`",
            "focus": (
                "Look for hyperbolic intensifiers ('completely out of control', 'as if possessed', "
                "'fatal temptation', 'extreme uncertainty', 'most violent pulses', 'hunting euphoria') "
                "used to dramatize laboratory findings."
            ),
        },
        "criteria": [
            {
                "what": "Restrained, clinical, matter-of-fact precision",
                "signals": [
                    "Relies on concrete numbers and plain verbs rather than dramatic adverbs",
                    "Zero melodramatic phrasing or sensationalized adjectives",
                ],
            },
            {
                "what": "Moderate narrative emphasis",
                "signals": [
                    "1 to 2 vivid descriptors across the entire article",
                    "Primarily understated prose",
                ],
            },
            {
                "what": "High density of hyperbolic AI melodrama and sensationalized modifiers",
                "signals": [
                    "4 or more dramatic intensifiers ('completely out of control', 'as if possessed', 'fatal', 'extreme', 'most violent', 'euphoria') across sections",
                    "Repeatedly uses sensationalized adjectives to dramatize standard laboratory findings",
                ],
            },
        ],
    },
    "retrospective_and_epistemic_authenticity": {
        "type": "choice",
        "instructions": {
            "question": (
                "How do `article.retrospective_en`, `article.references_en`, and "
                "`metrics.explicit_study_limitation_or_sample_size_mentions` handle production reflection "
                "and scientific evidence boundaries?"
            ),
            "inspect": "`article.retrospective_en`, `article.references_en`, and `metrics.explicit_study_limitation_or_sample_size_mentions`",
            "focus": (
                "Distinguish between candid craft trade-offs with explicit study limitations "
                "versus a smooth, self-praising summary that omits all methodological boundaries."
            ),
        },
        "criteria": {
            "candid_craft_and_evidence_boundaries": {
                "what": (
                    "Discusses specific creative trade-offs or visual translation friction, and explicitly "
                    "discloses scientific boundaries (e.g., sample sizes, animal-to-human extrapolation limits, "
                    "correlational vs causal scope, or replication caveats)."
                ),
                "not_for": "Polished summaries that only praise the author's own rigor and visual design while omitting all sample sizes and study limitations.",
                "examples": [
                    "We discarded the aging-avatar study after finding its replication failed; note that Ersner-Hershfield's fMRI sample was only n=18 and measures correlation rather than causation."
                ],
            },
            "smooth_promotional_self_justification": {
                "what": (
                    "Reads like a polished, self-congratulatory summary that contrasts 'superficial others' "
                    "with the author's own 'solid evidence' and smoothly explains visual choices, while omitting "
                    "all sample sizes and methodological caveats (`explicit_study_limitation_or_sample_size_mentions == 0`)."
                ),
                "not_for": "Candid retrospectives that disclose evidentiary limits or internal devops bug reports.",
                "examples": [
                    "Most content on this topic stops at superficial advice; we cut the fluff, kept three solid evidence chains, and used a restrained color palette so viewers intuitively grasp the mechanism."
                ],
            },
            "internal_devops_bug_report": {
                "what": "Dumps internal engineering logs, CLI flags, GPU queue bugs, or audio loudness parameters irrelevant to general readers.",
                "not_for": "Audience-facing content and visual direction discussion.",
                "examples": [
                    "Fixed 0.1 dBTP limiter clipping and resolved Orin GPU queue deadlock in Phase 4."
                ],
            },
            "unclear": {
                "what": "Does not clearly match any category."
            },
        },
    },
    "overall_ai_essay_cadence_risk": {
        "type": "noul",
        "instructions": {
            "question": (
                "Would a discerning human editor perceive `article.paragraphs_en` as exhibiting an "
                "AI-generated popular-science essay cadence (repeated 'not X, but Y' contrast hooks, "
                "symmetric '[Year] [University] [Scientist]' section templates, and neat metaphorical closer punchlines)?"
            ),
            "inspect": "`article.paragraphs_en`, `article.paragraph_closers_en`, and `metrics`",
            "focus": "Evaluate structural symmetry, contrastive staging habits, and ending predictability rather than surface buzzwords.",
        },
        "criteria": {
            "true": {
                "what": (
                    "Exhibits recognizable LLM essay scaffolding: repeated 'not X, but Y' contrast hooks, "
                    "uniform '[Year] [University] [Scientist]' section templates, hyperbolic modifiers, "
                    "and polished metaphorical one-liner endings."
                )
            },
            "false": {
                "what": "Reads with distinctive, asymmetric human authorship: varied paragraph endings, direct unadorned claims, and candid evidentiary caveats.",
                "not_for": "Polished, symmetrical popular-science essays that rely on formulaic contrastive staging and neat metaphorical wrap-ups.",
            },
        },
    },
}

X_ARTICLE_AI_TASTE_THRESHOLDS: Dict[str, Any] = {
    "max_contrastive_staging_score": 1.2,
    "required_closer_style": "concrete_factual_termination",
    "required_section_cadence": "organic_asymmetric_flow",
    "max_dramatic_modifier_score": 1.2,
    "required_retrospective_style": "candid_craft_and_evidence_boundaries",
    "max_overall_ai_cadence_prob": 0.40,
}

# Alias for backward compatibility
X_ARTICLE_PROBES = X_ARTICLE_AI_TASTE_PROBES


# ==============================================================================
# 3. Topic-agnostic AI-flavor questionnaire (any English article or narration script)
#    Two kinds of questions, answered by Jev in one parallel call:
#      - AI_FLAVOR_PROBES: whole-text judgments (opening, ending, voice, ...).
#      - AI_FLAVOR_CANDIDATE_CHECKS: one atomic check per regex candidate that
#        studio/ai_flavor.py finds; the module counts the confirmed ones (Jev cannot
#        count, Rule 1) and converts the count into a rate per 1,000 words (Rule 4).
#    Weights and option values live in AI_FLAVOR_SCORING, never in the prompts.
#    The saturation rates are provisional (set 2026-09-26, not yet calibrated).
# ==============================================================================

AI_FLAVOR_PROBES: Dict[str, Any] = {
    "opening_move": {
        "type": "choice",
        "instructions": {
            "question": "How does the text open, judged from `text.first_sentences`?",
            "inspect": "`text.first_sentences`",
            "focus": "Judge only the first move of the whole text.",
        },
        "criteria": {
            "direct_specific_start": {
                "what": "Starts with a specific fact, event, claim, or question tied to this particular piece.",
                "not_for": "Generic scene-setting or an imagined 'you' scenario.",
                "examples": ["In 1967, a lab in Philadelphia noticed that its dogs had stopped trying."],
            },
            "second_person_scenario_hook": {
                "what": "Opens by placing the reader in an imagined everyday scene ('You lie in bed...', 'Imagine you...').",
                "not_for": "A real reported event about a named person.",
                "examples": ["You open the fridge, stare for ten seconds, and close it again."],
            },
            "generic_scene_setting": {
                "what": "Opens with a broad statement that could start any text on the topic.",
                "not_for": "An opening that already contains a specific fact.",
                "examples": ["In today's fast-paced world, attention has become a scarce resource.",
                             "Throughout history, humans have always sought meaning."],
            },
            "assistant_preamble": {
                "what": "Opens like a chat reply: acknowledges a request, praises a question, or restates the task.",
                "not_for": "Any opening written for a general audience.",
                "examples": ["Certainly! Here's an overview of the topic.", "Great question. Let's break it down."],
            },
            "unclear": {"what": "The opening does not fit any option."},
        },
    },
    "closing_move": {
        "type": "choice",
        "instructions": {
            "question": "How does the text end, judged from `text.last_sentences`?",
            "inspect": "`text.last_sentences`",
            "focus": "Judge only the final move of the whole text.",
        },
        "criteria": {
            "plain_close": {
                "what": "Stops on a concrete fact, a specific step, or an open question, with no wrap-up line.",
                "not_for": "Endings that restate the thesis or compress it into a maxim.",
                "examples": ["The trial ends in March, and nobody has published the second-year data yet."],
            },
            "aphorism_punchline": {
                "what": "Closes on a neat, quotable maxim or metaphor that ties the whole piece up with a bow.",
                "not_for": "Plain factual endings.",
                "examples": ["When the noise stops, the signal finally speaks.", "Progress isn't a sprint; it's a habit."],
            },
            "summary_recap": {
                "what": "Restates the main points in summary form.",
                "not_for": "A single new fact at the end.",
                "examples": ["In short, three things matter: sleep, light, and timing.",
                             "Ultimately, it all comes down to consistency."],
            },
            "motivational_imperative": {
                "what": "Ends with a slogan-like command or encouragement aimed at the reader.",
                "not_for": "A specific, checkable instruction such as a setting to change or a number to use.",
                "examples": ["Take back control of your mornings today.", "Start small, stay consistent, and trust the process."],
            },
            "assistant_signoff": {
                "what": "Ends like a chat assistant: offers more help or hopes the text was useful.",
                "not_for": "Any ending written for a general audience.",
                "examples": ["I hope this helps!", "Let me know if you'd like a shorter version."],
            },
            "unclear": {"what": "The ending does not fit any option or is missing."},
        },
    },
    "hedged_non_commitment": {
        "type": "score",
        "instructions": {
            "question": "How much does `text.full` avoid committing to a conclusion?",
            "inspect": "`text.full`",
            "focus": "'It depends', 'everyone is different', 'on one hand... on the other hand', balanced lists that never land on a judgment.",
        },
        "criteria": [
            {"what": "Takes clear positions and says why", "signals": ["Direct verdicts", "Limits stated specifically"]},
            {"what": "Some reflexive hedging", "signals": ["One or two 'it depends' moves"]},
            {"what": "Avoids any verdict", "signals": ["Every point balanced by its opposite", "Ends without a position"]},
        ],
    },
    "moralizing_reminders": {
        "type": "score",
        "instructions": {
            "question": "How much does `text.full` insert reminders, disclaimers, or moral lessons the reader did not need?",
            "inspect": "`text.full`",
            "focus": "'It's important to remember', 'Remember:', 'Always consult a professional', lecturing asides.",
        },
        "criteria": [
            {"what": "No inserted reminders or lessons", "signals": ["Advice, if any, is concrete and on topic"]},
            {"what": "One inserted reminder or lesson", "signals": ["A single 'remember that' aside"]},
            {"what": "Repeated reminders, disclaimers, or moralizing", "signals": ["Several lecture-like asides", "Wellbeing notes unrelated to the point"]},
        ],
    },
    "assistant_residue": {
        "type": "noul",
        "instructions": {
            "question": "Does `text.full` contain residue from a chat assistant?",
            "inspect": "`text.full`",
            "focus": "'Certainly!', 'I hope this helps', 'As an AI', 'Would you like me to', placeholder brackets, knowledge-cutoff remarks.",
        },
        "criteria": {
            "true": {"what": "At least one clear chat-assistant phrase or placeholder is present."},
            "false": {"what": "Written entirely for a general audience with no assistant phrasing.",
                      "not_for": "Texts with 'I hope this helps' or similar."},
        },
    },
    "stock_phrasing": {
        "type": "score",
        "instructions": {
            "question": "How much does `text.full` rely on stock phrases and ready-made imagery?",
            "inspect": "`text.full`",
            "focus": "'a testament to', 'the weight of', 'a sense of', 'navigate the complexities', 'in today's world', 'a tapestry of', whispers or echoes used as filler imagery.",
        },
        "criteria": [
            {"what": "Fresh or plain wording", "signals": ["No stock phrases"]},
            {"what": "Some stock phrasing", "signals": ["1 or 2 ready-made phrases"]},
            {"what": "Stock phrasing throughout", "signals": ["3 or more ready-made phrases or images"]},
        ],
    },
    "detail_specificity": {
        "type": "choice",
        "instructions": {
            "question": "Are the details in `text.full` particular to this piece or interchangeable placeholders?",
            "inspect": "`text.full`",
            "focus": "Particular: named people, places, dates, odd or first-hand observations that could not be pasted into another text. Placeholder: 'many people', 'a busy professional', 'studies show', 'scientists found'.",
        },
        "criteria": {
            "particular_details": {
                "what": "Most details are specific and could not be swapped into another text on the same topic.",
                "not_for": "Texts whose examples are generic or unnamed.",
                "examples": ["The cake was more like sawdust than wartime bread.",
                             "At 5:40 the lab's freezer alarm went off for the third time that week."],
            },
            "generic_details": {
                "what": "Details are interchangeable placeholders or unnamed authorities.",
                "not_for": "Texts full of named, checkable particulars.",
                "examples": ["Many people struggle with this every day.", "Studies show that small changes can make a big difference."],
            },
            "mixed": {"what": "A real mix of particular and generic details."},
            "unclear": {"what": "Too short or too abstract to judge."},
        },
    },
    "authorial_voice": {
        "type": "choice",
        "instructions": {
            "question": "Does `text.full` carry a distinctive authorial voice?",
            "inspect": "`text.full`",
            "focus": "Distinctive: idiosyncratic word choices, humor with timing, asides, personal stakes, specific admissions of uncertainty. Default: smooth, even, and interchangeable with any competent writer.",
        },
        "criteria": {
            "distinctive_voice": {
                "what": "Word choice and asides make the writer recognizable.",
                "not_for": "Polished but anonymous prose.",
                "examples": ["I tried this for a week and hated every minute of the first three days."],
            },
            "default_polished_voice": {
                "what": "Smooth, uniformly polished prose with no personal fingerprint.",
                "not_for": "Prose with idiosyncratic wording, humor, or personal stakes.",
                "examples": ["This simple yet powerful approach can help you regain control."],
            },
            "mixed": {"what": "Moments of voice inside mostly default prose."},
            "unclear": {"what": "Too short to judge."},
        },
    },
    "tell_after_show": {
        "type": "score",
        "instructions": {
            "question": "How often does `text.full` tell the reader what to feel, or what a scene or fact 'really means', right after showing it?",
            "inspect": "`text.full`",
            "focus": "Count only interpretive add-ons such as 'It was a reminder that...', 'This shows that...', 'That moment taught me...'. Explaining how a mechanism works is the job of an explainer and does not count.",
        },
        "criteria": [
            {"what": "Trusts the reader", "signals": ["Scenes and facts are left to speak", "Explanations stay on how things work"]},
            {"what": "Occasional telling", "signals": ["One or two sentences that spell out the meaning or feeling"]},
            {"what": "Tells after nearly every scene or fact", "signals": ["Most images or facts are followed by their emotional or moral meaning"]},
        ],
    },
    "beat_uniformity": {
        "type": "choice",
        "instructions": {
            "question": "Do the beats in `text.sentences` follow the content or a fixed template?",
            "inspect": "`text.sentences` and `metrics.sentence_length_words`",
            "focus": "Template signs: every beat has the same shape and weight, or consecutive beats repeat one formula such as claim, then a study, then a named term, then an everyday analogy.",
        },
        "criteria": {
            "organic_structure": {
                "what": "Beats differ in shape and length because the content differs.",
                "not_for": "Texts where consecutive beats repeat one formula.",
            },
            "templated_beats": {
                "what": "Beats are cut to the same shape and weight, or repeat one formula.",
                "not_for": "Texts whose structure clearly follows the material.",
                "examples": ["A study found X. This is called Y. It's like Z in your daily life. (repeated for each point)"],
            },
            "unclear": {"what": "Too short to judge."},
        },
    },
    "rhythm_variation": {
        "type": "choice",
        "instructions": {
            "question": "Is sentence rhythm in `text.sentences` varied on purpose?",
            "inspect": "`metrics.sentence_length_words`, `metrics.sentence_length_cv`, `reference.sentence_length_cv` and `text.sentences`",
            "focus": "Purposeful: short fragments for emphasis next to longer explanatory sentences. Compare with the genre reference, since scripts read aloud are more even by design.",
        },
        "criteria": {
            "purposeful_variation": {"what": "Sentence length and shape change for effect.", "not_for": "Evenly sized sentences throughout."},
            "uniform_rhythm": {"what": "Sentences are similar in length and shape throughout.",
                               "not_for": "Clear use of short fragments and long sentences for effect."},
            "unclear": {"what": "Too short to judge."},
        },
    },
    "reader_address_saturation": {
        "type": "score",
        "instructions": {
            "question": "How heavily does `text.full` lean on addressing the reader as 'you'?",
            "inspect": "`metrics.second_person_per_1k`, `reference.second_person_per_1k` and `text.full`",
            "focus": "Compare the rate with the human reference for the same genre. Instructions that genuinely require 'you' count less than 'you' used as a narrative device in every beat.",
        },
        "criteria": [
            {"what": "Near or below the human reference", "signals": ["'You' used where it is needed"]},
            {"what": "Clearly above the reference", "signals": ["About twice the human rate"]},
            {"what": "Saturated", "signals": ["Three times the human rate or more", "Nearly every beat is framed around 'you'"]},
        ],
    },
    "overall_default_llm_prose": {
        "type": "noul",
        "instructions": {
            "question": "Would a discerning editor who reads a lot of model output perceive `text.full` as default language-model prose?",
            "inspect": "`text.full`",
            "focus": "Overall impression of structure, rhetoric, and voice rather than any single word.",
        },
        "criteria": {
            "true": {"what": "Reads like default model prose."},
            "false": {"what": "Reads like a specific human writer.", "not_for": "Polished, templated, anonymous prose."},
        },
    },
}

# One template per candidate type; "{key}" is replaced by the candidate's field name in
# `candidates` (e.g. reframe_0). studio/ai_flavor.py finds the candidates with regexes.
AI_FLAVOR_CANDIDATE_CHECKS: Dict[str, Any] = {
    "contrast_reframe": {
        "source": "reframe",
        "type": "noul",
        "question": "Is `candidates.{key}` a genuine contrastive reframe, where the writer denies one framing only to assert another as the real point?",
        "focus": "Read it in the context of `text.full`. Patterns: 'X isn't Y. It's Z.', 'not X, but Y', 'It's not about X, it's about Y', 'You don't need X; you need Y'.",
        "criteria": {
            "true": {"what": "Negates a framing, then asserts a replacement framing as the real point.",
                     "examples": ["That isn't laziness. It's a design problem.", "It's not about the money; it's about control."]},
            "false": {"what": "A plain negative fact, a list item, or two sentences that do not trade one framing for another.",
                      "not_for": "Pairs whose second sentence re-labels what the first one denied.",
                      "examples": ["The drug didn't work in mice. The team moved on to rats."]},
        },
    },
    "significance_inflation": {
        "source": "superlative",
        "type": "noul",
        "question": "Does `candidates.{key}` inflate importance with a superlative or grand claim that the text does not support with a named measurement?",
        "focus": "Literal comparisons backed by a number or a named study do not count.",
        "criteria": {
            "true": {"what": "An unsupported superlative or grand claim.",
                     "examples": ["This is the most powerful force in the human mind.", "This one habit changes everything."]},
            "false": {"what": "Ordinary, literal, or measured wording.",
                      "not_for": "Claims of 'the most', 'the strongest', or 'of all time' without a measurement.",
                      "examples": ["It was the largest trial in 2019, with 4,000 participants.", "Most of the 40 volunteers finished the course."]},
        },
    },
    "stat_grounding": {
        "source": "number",
        "type": "choice",
        "question": "What kind of number claim does `candidates.{key}` make?",
        "focus": "Judge the sentence against `text.full`: does the text name who measured the effect and what exactly was measured?",
        "criteria": {
            "not_a_statistic": {"what": "Times, dates, counts in a story, or instructions; no measured effect is claimed.",
                                "examples": ["You wake up at 7:00 AM.", "Set a 5-minute timer."]},
            "grounded_statistic": {"what": "A measured effect with a named source or study and a concrete measured quantity.",
                                   "not_for": "Effects given without a source or attached to a vague construct.",
                                   "examples": ["In a 2018 trial with 212 adults, average sleep rose by 21 minutes a night."]},
            "ungrounded_statistic": {"what": "A precise-sounding effect with no source, or attached to a vague construct nobody measures directly.",
                                     "not_for": "Numbers that name both the study and the measured quantity.",
                                     "examples": ["This trick boosts focus by 47%.", "Journaling raises your emotional resilience by 42%."]},
            "unclear": {"what": "Cannot tell whether a measured effect is claimed."},
        },
    },
    "trailing_commentary": {
        "source": "trailing",
        "type": "noul",
        "question": "Does `candidates.{key}` end by appending a comment about its own significance?",
        "focus": "', highlighting its importance', ', underscoring the need for', ', a reminder that...'. A trailing clause that adds a new concrete action or fact does not count.",
        "criteria": {
            "true": {"what": "The tail interprets the significance of the main clause.",
                     "examples": ["The city added bike lanes, highlighting its commitment to sustainability."]},
            "false": {"what": "The tail adds a concrete action or fact, or there is no interpretive tail.",
                      "examples": ["He left the room, slamming the door behind him."]},
        },
    },
    "reflexive_triads": {
        "source": "triad",
        "type": "noul",
        "question": "Is `candidates.{key}` a padded, rhythmic list of three rather than a real list whose three items are all needed?",
        "focus": "Padded triads repeat one idea three ways or add a vague third item for rhythm.",
        "criteria": {
            "true": {"what": "Three items chosen for rhythm; they overlap or the third adds little.",
                     "examples": ["clear, concise, and compelling", "hope, fear, and determination"]},
            "false": {"what": "A real list of three distinct, necessary items.",
                      "examples": ["flour, eggs, and milk", "the red, green, and blue channels of the sensor"]},
        },
    },
    "llm_vocabulary": {
        "source": "llm_word",
        "type": "noul",
        "question": "In `candidates.{key}`, is the flagged word used as decoration where a plainer word would say the same thing?",
        "focus": "The candidate reads 'WORD: <word> | SENTENCE: <sentence>'. A literal, precise use does not count.",
        "criteria": {
            "true": {"what": "Decorative use of a model-favored word.",
                     "examples": ["This study underscores the intricate tapestry of human memory."]},
            "false": {"what": "The word is the plain, precise term for what is meant.",
                      "examples": ["The dye turns a vibrant red when the pH drops below 4."]},
        },
    },
    "phrase_recycling": {
        "source": "repeat",
        "type": "noul",
        "question": "Is the repetition described in `candidates.{key}` filler rather than a deliberate defined term or motif?",
        "focus": "The candidate reads 'PHRASE: <phrase> x<count> | SENTENCES: ...'. A named technical term or one extended metaphor repeated on purpose does not count.",
        "criteria": {
            "true": {"what": "The same wording is recycled without adding information.",
                     "examples": ["'a game-changing shift' used in three consecutive paragraphs"]},
            "false": {"what": "A defined term, a proper name, or a deliberate motif.",
                      "examples": ["'working memory' repeated as the technical term being explained"]},
        },
    },
}

# How each answer becomes AI-flavor points (0 = human-like, 1 = AI-like) and how much it weighs.
# Weights follow the evidence grade of each indicator (see the AI-flavor scale page, 2026-09-26):
# validated on corpora = 2-3, expert consensus = 1-1.5, genre-sensitive or weak = 0.5.
# Whole-text choice options mapped to None are "not applicable" and drop out of the index.
# Candidate checks: value = min(1, confirmed per 1,000 words / saturation_per_1k);
# stat_grounding: value = share of measured-effect numbers that are ungrounded (fact-risk flag).
# "weight_by_genre" overrides the weight for one genre (evidence noted beside each override).
AI_FLAVOR_SCORING: Dict[str, Any] = {
    "opening_move": {"weight": 1.0, "values": {"direct_specific_start": 0.0, "second_person_scenario_hook": 0.6,
                                               "generic_scene_setting": 1.0, "assistant_preamble": 1.0, "unclear": None}},
    # YouTube narration conventionally ends on a recap or call to action: complete human SciShow Psych
    # scripts scored higher here than pipeline scripts (20 vs 20, 2026-09-26), so it counts less there.
    "closing_move": {"weight": 2.0, "weight_by_genre": {"narration": 0.5},
                     "values": {"plain_close": 0.0, "aphorism_punchline": 1.0, "summary_recap": 0.8,
                                               "motivational_imperative": 0.8, "assistant_signoff": 1.0, "unclear": None}},
    # Science narration hedges honestly ("researchers aren't sure yet"); human scripts scored far higher
    # than pipeline scripts (AUC 0.07), so it is reported but not counted for narration.
    "hedged_non_commitment": {"weight": 1.0, "weight_by_genre": {"narration": 0.0}},
    "moralizing_reminders": {"weight": 1.0},
    "assistant_residue": {"weight": 2.0},
    "stock_phrasing": {"weight": 1.0},
    "detail_specificity": {"weight": 2.0, "values": {"particular_details": 0.0, "generic_details": 1.0,
                                                     "mixed": 0.5, "unclear": None}},
    "authorial_voice": {"weight": 1.5, "values": {"distinctive_voice": 0.0, "default_polished_voice": 1.0,
                                                  "mixed": 0.5, "unclear": None}},
    "tell_after_show": {"weight": 1.0},
    "beat_uniformity": {"weight": 1.5, "values": {"organic_structure": 0.0, "templated_beats": 1.0, "unclear": None}},
    "rhythm_variation": {"weight": 0.5, "values": {"purposeful_variation": 0.0, "uniform_rhythm": 1.0, "unclear": None}},
    "reader_address_saturation": {"weight": 1.0},
    "overall_default_llm_prose": {"weight": 0.0},
    "contrast_reframe": {"weight": 3.0, "saturation_per_1k": 10.0},
    "significance_inflation": {"weight": 2.0, "saturation_per_1k": 7.0},
    # A factual-risk flag, not a style signal: it caught an unsourced "30%" but did not separate human
    # from pipeline narration (AUC 0.36-0.51). Reported separately, outside the index.
    "stat_grounding": {"weight": 0.0, "fact_risk": True},
    "trailing_commentary": {"weight": 1.5, "saturation_per_1k": 10.0},
    "reflexive_triads": {"weight": 0.5, "saturation_per_1k": 10.0},
    "llm_vocabulary": {"weight": 1.0, "saturation_per_1k": 7.0},
    "phrase_recycling": {"weight": 1.0, "saturation_per_1k": 7.0},
}
