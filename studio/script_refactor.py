"""
script_refactor.py - Plain English & Plain Chinese Refactoring Tool for Video Studio.
Transforms academic, jargon-heavy video essay scripts into clear, conversational,
high-retention plain language (Flesch Reading Ease >= 68.0, Grade 4.0~7.2).
Updates manifest.json, script_en.txt, and script_zh.md, verifies gates with script_linter,
and optionally re-triggers Orin TTS synthesis and timing.
"""

import os
import sys
import json
import shutil
import re
import subprocess
import argparse
from typing import Dict, List, Tuple, Any, Optional

from studio.script_linter import (
    analyze_script,
    ACADEMIC_JARGON_PATTERNS,
    UNCONTRACTED_PATTERNS,
    SPELLED_NUMERAL_PATTERNS,
)

# -------------------------------------------------------------------------
# Verified Plain English & Plain Chinese Curated Datasets for Active Topics
# -------------------------------------------------------------------------

TOPIC_REFACTORS = {
    "how-dopamine-receptors-work": {
        "title": "How Dopamine Receptors Actually Work: The Downregulation Trap",
        "preset": "standard",
        "clips": [
            {
                "id": 1,
                "title_zh": "刷屏的虚无",
                "vo_en": "You sit on the edge of your bed, scrolling past dozens of videos without feeling a single spark of joy.",
                "vo_zh": "你坐在床沿，刷过几十条短视频，心里感受不到哪怕一丝真正的快乐。"
            },
            {
                "id": 2,
                "title_zh": "落空的承诺",
                "vo_en": "You tell yourself you just need more discipline. But even your morning coffee or favorite hobbies feel dull and empty.",
                "vo_zh": "你总觉得自己只是缺乏自律。但现在，连早上的咖啡和心爱的爱好，都变得索然无味。"
            },
            {
                "id": 3,
                "title_zh": "自保的刹车",
                "vo_en": "You aren't lazy. What you're dealing with is a built-in defense system called receptor burnout.",
                "vo_zh": "你不是懒惰。你面对的，是大脑为了自我保护而拉起的一道刹车网：受体钝化。"
            },
            {
                "id": 4,
                "title_zh": "天线隐喻",
                "vo_en": "Think of dopamine receptors as tiny antennas on your brain cells. Their only job is to catch chemical signals and turn them into drive.",
                "vo_zh": "把多巴胺受体想象成脑细胞上的微型生物天线。它们唯一的职责，就是捕获信号并把它变成做事的干劲。"
            },
            {
                "id": 5,
                "title_zh": "巨浪冲击",
                "vo_en": "In nature, dopamine came in tiny drops from finding berries. Modern feeds blast those antennas with a firehose.",
                "vo_zh": "在远古自然界，多巴胺像水滴一样，只有找到野果时才来一点。现代软件却用高压水枪对着天线狂轰滥炸。"
            },
            {
                "id": 6,
                "title_zh": "沃尔考 2001 脑成像",
                "vo_en": "In 2001, Dr. Nora Volkow used brain scans to see what happens when the brain is flooded with nonstop stimulation.",
                "vo_zh": "2001 年，诺拉·沃尔考博士利用脑扫描技术，观察了大脑在持续超载刺激下的真实变化。"
            },
            {
                "id": 7,
                "title_zh": "动力天线回缩",
                "vo_en": "Scans showed the brain's motivation hub lost 16% of its antennas. Your cells pull them inside to keep from frying.",
                "vo_zh": "脑扫描证实：大脑动力中枢损失了 16% 的天线。脑细胞为了自保，把天线缩回了身体里。"
            },
            {
                "id": 8,
                "title_zh": "前额叶断电",
                "vo_en": "With fewer antennas, your front brain loses steam. It gets twice as hard to focus or resist sudden urges.",
                "vo_zh": "天线变少了，前额叶控制中心也跟着断电。你想集中注意力或抗拒诱惑，难度直接翻倍。"
            },
            {
                "id": 9,
                "title_zh": "跷跷板失衡",
                "vo_en": "Dr. Anna Lembke compares this to a playground seesaw. Pleasure and pain sit on the exact same balance beam.",
                "vo_zh": "安娜·伦布克博士把这比作一个跷跷板：快乐和痛苦，坐在同一根平衡木的两端。"
            },
            {
                "id": 10,
                "title_zh": "痛苦巨石配重",
                "vo_en": "Your brain hates staying tilted. When an app pushes the pleasure side down, your brain drops heavy weights on the pain side to level it out.",
                "vo_zh": "大脑最讨厌失衡。当刷视频猛压下快乐端时，大脑就会在痛苦端扔下一块巨石，硬把它扳平。"
            },
            {
                "id": 11,
                "title_zh": "次基线虚无陷阱",
                "vo_en": "When you finally lock your phone, the pleasure evaporates instantly, but the heavy pain weight stays right there, leaving you empty and restless.",
                "vo_zh": "等你锁上手机，快乐瞬间蒸发了，可痛苦端的沉重巨石还在。你立刻陷入莫名的烦躁与空虚。"
            },
            {
                "id": 12,
                "title_zh": "追逐幻影",
                "vo_en": "Now you grab your phone not to feel great, but just to stop feeling miserable. That's the dopamine trap.",
                "vo_zh": "此时你再去摸手机，根本不是想爽，只是想摆脱那种难受。这就是多巴胺陷阱。"
            },
            {
                "id": 13,
                "title_zh": "重生的希望",
                "vo_en": "The good news is that brain cells are flexible. When the artificial flood stops, those antennas naturally sprout back out.",
                "vo_zh": "好消息是，脑细胞弹性极强。只要掐断持续的人工刺激巨浪，缩回去的天线就会重新长出来。"
            },
            {
                "id": 14,
                "title_zh": "14天基线重置",
                "vo_en": "Clinical studies show your antenna count begins a clear reset within 14 days of cutting out high-friction digital feeds.",
                "vo_zh": "临床研究表明：只要远离高频数字刺激，你的天线数量在 14 天内就会出现肉眼可见的重置。"
            },
            {
                "id": 15,
                "title_zh": "构筑物理屏障",
                "vo_en": "Protect your receptors with simple physical barriers: charge your phone outside the bedroom, take cool showers, and sit quietly without screens.",
                "vo_zh": "用简单的物理屏障护住你的天线：把手机拿到卧室外充电，冲个凉水澡，安静地发会呆。"
            },
            {
                "id": 16,
                "title_zh": "重获真实驱动力",
                "vo_en": "When your antennas heal, everyday life feels rich again. You don't need more dopamine; you just need fewer spikes.",
                "vo_zh": "当天线重新布满，真实生活会再次变得生机盎然。你不需要更多的多巴胺，你只需要更少的尖峰刺激。"
            }
        ]
    },

    "how-to-stop-overthinking": {
        "title": "How to Stop Overthinking: The Stoic Dichotomy of Control",
        "preset": "standard",
        "clips": [
            {
                "id": 1,
                "title_zh": "深夜回放",
                "vo_en": "It's 2:00 AM, and your tired brain is replaying a 30-second chat from 3 weeks ago over and over.",
                "vo_zh": "凌晨 2:00，你疲惫的大脑还在一遍又一遍地回放 3 周前一段仅 30 秒的日常闲聊。"
            },
            {
                "id": 2,
                "title_zh": "解构的幻觉",
                "vo_en": "You think if you analyze the words one more time, you can rewrite the past or make tomorrow safe.",
                "vo_zh": "你总觉得只要再把那些话拆开琢磨一遍，就能改写过去，或者消除明天所有的不确定性。"
            },
            {
                "id": 3,
                "title_zh": "警戒雷达卡死",
                "vo_en": "Your brain isn't broken. It's a survival machine stuck in threat-watch mode that forgets how to shut down.",
                "vo_zh": "你的大脑没有坏掉。它只是一个天生的危机探测器，不小心卡在了警戒模式，忘了怎么关机。"
            },
            {
                "id": 4,
                "title_zh": "空转的引擎",
                "vo_en": "Think of it like an engine. Good planning leads to action. Overthinking is just slamming the gas while stuck in neutral.",
                "vo_zh": "把这想象成汽车引擎。好的规划会带来行动；而过度思考，只是把车挂在空挡拼命狂踩油门。"
            },
            {
                "id": 5,
                "title_zh": "霍克斯玛 2008 研究",
                "vo_en": "In 2008, Dr. Susan Nolen-Hoeksema showed that looping thoughts crush your ability to solve real problems.",
                "vo_zh": "2008 年，苏珊·诺兰-霍克斯玛博士的研究证实：在脑海里打转的死循环，会严重削弱你解决现实问题的能力。"
            },
            {
                "id": 6,
                "title_zh": "过热的担忧回路",
                "vo_en": "Brain scans show overthinking locks your worry circuits on full blast, spinning out imaginary disasters that never happen.",
                "vo_zh": "脑扫描显示：内耗会让大脑的担忧回路全开，凭空捏造出一堆根本不会发生的假警报。"
            },
            {
                "id": 7,
                "title_zh": "负面记忆黑洞",
                "vo_en": "When your mood dips, your mind blocks out wins and only drags up old mistakes from the archive.",
                "vo_zh": "一旦情绪低落，大脑就会主动屏蔽过去的胜利，专门把以前搞砸的旧账全翻出来。"
            },
            {
                "id": 8,
                "title_zh": "虚脱的代价",
                "vo_en": "The cost is heavy. You burn through hours of vital energy without taking a single real step forward.",
                "vo_zh": "这种代价是极度沉重的。你白白烧光了几个小时的心力，现实中却连半步都没有跨出去。"
            },
            {
                "id": 9,
                "title_zh": "斯多葛控制指南",
                "vo_en": "2,000 years ago, the thinker Epictetus shared the cure: draw a sharp line between what you control and what you don't.",
                "vo_zh": "2,000 年前，哲学家爱比克泰德就给出了良药：在你能掌控的和不能掌控的事情之间，划一道清晰的界线。"
            },
            {
                "id": 10,
                "title_zh": "两个篮子",
                "vo_en": "Life splits into two simple buckets: things entirely up to you, and things that aren't.",
                "vo_zh": "生活其实只分两个简单的篮子：完全由你决定的事，以及根本不在你掌控中的事。"
            },
            {
                "id": 11,
                "title_zh": "拔河的泥潭",
                "vo_en": "Most anxiety comes from pulling hard on a rope tied to things you can't move, like other people's opinions.",
                "vo_zh": "你所有的焦虑，都源于你拼命拉扯一根系在重物上的绳子：比如别人的眼光或已经发生的过去。"
            },
            {
                "id": 12,
                "title_zh": "松开绳索",
                "vo_en": "Deep peace starts the second you drop the rope. You can't change what people think; you can only choose what you do next.",
                "vo_zh": "真正的平静，始于你松开绳子的那一刻。你管不了别人怎么想；你只能掌控自己下一步怎么做。"
            },
            {
                "id": 13,
                "title_zh": "5分钟白纸倾倒法",
                "vo_en": "To break the loop tonight, do a quick 5-minute brain dump. Never argue with a racing mind in the dark.",
                "vo_zh": "今晚要想打破这个死循环，执行 5 分钟白纸倾倒法。绝不要在黑暗中和一个狂转的大脑谈判。"
            },
            {
                "id": 14,
                "title_zh": "具象化落盘",
                "vo_en": "Dump every spinning worry straight onto a piece of paper. Moving thoughts onto paper stops your head from spinning.",
                "vo_zh": "把脑子里打转的每一个烦恼，原原本本地写在纸上。把杂念搬到纸面上，大脑的空转就会立刻刹车。"
            },
            {
                "id": 15,
                "title_zh": "划下爱比克泰德线",
                "vo_en": "Draw a line down the sheet. Cross out things out of your hands, and circle one small task you can do tomorrow.",
                "vo_zh": "在纸中间划一道竖线。划掉所有不在你掌控中的事，只挑出一个明天一早能做的小动作。"
            },
            {
                "id": 16,
                "title_zh": "重归深邃安宁",
                "vo_en": "You don't have to solve your whole life tonight. Just focus on the tiny step right in front of you.",
                "vo_zh": "你不需要在今晚把一辈子的问题都想明白。把注意力收回来，做好眼前这一小步就好。"
            }
        ]
    },

    "why-brain-wakes-you-up-3am": {
        "title": "Why Your Brain Wakes You Up at 3AM: The Ancient Night Watch Reflex",
        "preset": "long",
        "clips": [
            {"id": 1, "vo_en": "You snap awake in the pitch black. The glowing red digits on your clock read 3:17 AM.", "vo_zh": "你在漆黑中猛然惊醒。床头闹钟的红色荧光赫然写着：凌晨 3:17。"},
            {"id": 2, "vo_en": "There was no loud noise. There was no nightmare. Yet your heart is thumping as if someone just stepped into the room.", "vo_zh": "没有巨响，没有噩梦。但你的心跳正剧烈撞击肋骨，仿佛有人刚刚踏入了房间。"},
            {"id": 3, "vo_en": "You stare at the ceiling. Your body feels exhausted, but your mind is running in circles, replaying old mistakes.", "vo_zh": "你死死盯着天花板。身体明明疲惫不堪，大脑却在高速空转，疯狂回放过去的遗憾。"},
            {"id": 4, "vo_en": "Then comes the math: If I fall asleep in 10 minutes, I can still get 3 hours and 42 minutes of rest.", "vo_zh": "紧接着是熟悉的焦虑倒数：如果我能在 10 分钟内睡着，明早还能睡上 3 小时 42 分钟。"},
            {"id": 5, "vo_en": "You grab your phone, search for sleep disorders, and convince yourself that you're broken.", "vo_zh": "你抓起手机搜索睡眠障碍，认定自己的神经系统一定是彻底报废了。"},
            {"id": 6, "vo_en": "Here's the truth: your brain isn't broken. It's following an ancient survival program shaped by 300,000 years of human life.", "vo_zh": "但科学真相令人如释重负：你的大脑没有坏掉。它只是在执行一套经由 300,000 年演化打磨的远古生存程序。"},
            {"id": 7, "vo_en": "We're told that sleeping 8 straight hours is natural. But in human history, that idea is barely 150 years old.", "vo_zh": "社会告诉我们一觉睡足 8 小时是天经地义。但在演化长河中，这种观念满打满算只有 150 年历史。"},
            {"id": 8, "vo_en": "Before light bulbs became common in 1879, people lived in winter darkness that lasted 14 hours every night.", "vo_zh": "在 1879 年电灯普及前，人类在漫长冬夜里需要面对长达 14 个小时的无边黑暗。"},
            {"id": 9, "vo_en": "In 1992, Dr. Thomas Wehr ran a landmark study on human sleep patterns.", "vo_zh": "1992 年，精神病学家托马斯·维尔博士完成了一项打破现代常识的划时代睡眠实验。"},
            {"id": 10, "vo_en": "He put healthy volunteers in total darkness for 14 hours every night for a month.", "vo_zh": "他让健康的受试者每天在长达 14 小时的纯黑环境中生活，整整持续了一个月。"},
            {"id": 11, "vo_en": "Without electric lights, their sleep split into two 4-hour blocks, with 1 to 2 hours of calm awake time in the middle.", "vo_zh": "失去人造光源后，受试者的睡眠自然分裂为两段 4 小时的深睡，中间夹着 1 到 2 个小时的平静清醒。"},
            {"id": 12, "vo_en": "Historian Roger Ekirch found over 500 old records talking about first sleep and second sleep.", "vo_zh": "历史学家罗杰·埃基奇挖掘出超过 500 份古籍记录，全都在明确提及“头觉”与“次回觉”。"},
            {"id": 13, "vo_en": "Our ancestors called this midnight break the watch. It wasn't a flaw; it was a peaceful, quiet window.", "vo_zh": "我们的祖先将午夜清醒的时段称为“守夜”。它不是生理缺陷，而是一个安宁神圣的沉淀窗口。"},
            {"id": 14, "vo_en": "During this window, the body made extra calming hormones that melted away stress.", "vo_zh": "在这段守夜期，人体会分泌大量催乳素，带来深层冥想般的平静，彻底融化日常压力。"},
            {"id": 15, "vo_en": "In ancient times, a tribe where everyone slept deeply at the same time was easy prey.", "vo_zh": "在远古时代，一个所有人在夜里同时昏睡 8 小时的部落，早就被捕食者屠戮殆尽。"},
            {"id": 16, "vo_en": "Having people wake up in shifts meant someone was always watching the campfire and keeping guard.", "vo_zh": "自然交错的轮流清醒，确保了永远有人在守卫营火、巡视黑暗边界。"},
            {"id": 17, "vo_en": "Why do you wake up right around 3:00 AM? Three natural body rhythms collide at that exact time.", "vo_zh": "为什么偏偏是凌晨 3:00 左右惊醒？因为三条生理节律曲线在这一刻发生剧烈碰撞。"},
            {"id": 18, "vo_en": "First: Melatonin. Your sleep hormone peaks near 1:30 AM. By 3:00 AM, it drops fast, lightening your sleep.", "vo_zh": "曲线一：褪黑素。助眠激素在凌晨 1:30 见顶，到了 3:00 便断崖式回落，睡眠压力被大幅稀释。"},
            {"id": 19, "vo_en": "Second: Morning stress hormones. Hours before sunrise, your body trickles out warming chemicals to prepare for the day.", "vo_zh": "曲线二：皮质醇晨峰浪涌。日出前数小时，肾上腺便开始分泌微量激素，为身体提前预热。"},
            {"id": 20, "vo_en": "Third: Body heat. Around 3:30 AM, your core temperature drops to its lowest point of the entire night.", "vo_zh": "曲线三：核心体温。凌晨 3:30 前后，人体的核心体温跌入 24 小时周期内的绝对冰点。"},
            {"id": 21, "vo_en": "At the same time, if you had dinner at 7:00 PM, your body is low on stored fuel after 8 hours of fasting.", "vo_zh": "如果你晚上 7:00 吃完晚餐，空腹 8 小时后肝脏糖原储备已接近见底。"},
            {"id": 22, "vo_en": "To keep your brain fed, your system sends a tiny kick of adrenaline. That sudden kick wakes you right up.", "vo_zh": "为了防止大脑低血糖，身体紧急泵出一丝微量肾上腺素。这记微小的推力直接将你踢醒。"},
            {"id": 23, "vo_en": "Here's the catch: while your wake-up alarm is buzzing, your front brain is still completely asleep.", "vo_zh": "但致命的错位在于：警报中枢已经苏醒，你前额叶的理性控制台却还在深度休眠。"},
            {"id": 24, "vo_en": "Your rational brakes are off, so your inner alarm bell treats everyday worries like a five-alarm fire.", "vo_zh": "理性刹车尚未启动，情绪警铃把鸡毛蒜皮的琐碎心事，直接拉响成了火烧眉毛的生死危机。"},
            {"id": 25, "vo_en": "Notice how a scary 3:00 AM thought feels easy to solve by 9:00 AM once your thinking brain wakes up.", "vo_zh": "仔细想想：凌晨 3:00 让你吓出冷汗的难题，到了早晨 9:00 理性开机后，是不是立刻显得微不足道？"},
            {"id": 26, "vo_en": "Waking up in the middle of the night does no harm. What ruins your night is the panic that follows.", "vo_zh": "半夜醒来本身毫无伤害。真正毁掉你整晚的，是随之而来的次生恐慌。"},
            {"id": 27, "vo_en": "That panic sends a fresh surge of stress, locking your body in fight mode and locking out sleep.", "vo_zh": "恐慌诱发新的压力激素，把自主神经死死锁在作战状态，彻底关死了重返睡眠的大门。"},
            {"id": 28, "vo_en": "Sleep is one of the few things you can't force. The harder you try to fall asleep, the more awake you get.", "vo_zh": "睡眠是极少数无法通过意志力强求的生理状态。你越是用力想睡，神经系统就越发亢奋。"},
            {"id": 29, "vo_en": "Step 1: Drop the guilt. When you wake at 3:00 AM, tell yourself: My inner night watch is on duty. This is normal.", "vo_zh": "第一步：认知去羞耻化。3:00 醒来时在心底默念：我的远古哨兵正在巡逻，这再正常不过。"},
            {"id": 30, "vo_en": "Never look at your phone. Screen light hits the light sensors in your eyes, tricking your brain into thinking it's high noon and killing your second sleep.", "vo_zh": "绝不要摸手机。屏幕光线会击中眼底的光敏感受器，骗大脑以为正午已至，直接扼杀次回觉。"},
            {"id": 31, "vo_en": "If you're still awake after 20 minutes, get out of bed. Don't teach your brain that your bed is a place to stress.", "vo_zh": "如果躺了 20 分钟还没睡意，果断起床。绝不要让潜意识把床垫和烦躁死循环绑定在一起。"},
            {"id": 32, "vo_en": "Move to a dim chair in another room under warm amber light. Keep lights low to let sleep hormones rebuild.", "vo_zh": "移步到隔壁房间的暖光椅上。将光照压到最低，为正在重建的睡意激素护航。"},
            {"id": 33, "vo_en": "Do calm watch activities: flip through a paper book, listen to soft rain sounds, or just sit quietly.", "vo_zh": "做低刺激的守夜活动：翻翻纸质书，听听微弱的雨声，或者只是静静坐着发呆。"},
            {"id": 34, "vo_en": "Studies show that resting with your eyes closed gives your body 80% of the rest of light sleep.", "vo_zh": "脑科学证实：闭目静养所带来的细胞修复收益，高达浅层睡眠的 80%。"},
            {"id": 35, "vo_en": "Try two quick inhales through your nose, followed by one long, slow exhale through your mouth to slow your pulse.", "vo_zh": "练习生理性叹息：鼻腔连续两次短促吸气，随后嘴巴缓慢深长吐气，直接拨慢心率。"},
            {"id": 36, "vo_en": "Within 45 to 60 minutes, the stress surge fades, and heavy sleepiness returns to your eyes.", "vo_zh": "在 45 到 60 分钟内，激素回潮褪去，沉重的睡意会再次笼罩眼睑。"},
            {"id": 37, "vo_en": "Head back to bed and tuck in. You will drift right into second sleep, filled with rich dreams.", "vo_zh": "走回卧室钻进被窝。你将平稳滑入富含深度梦境的次回觉。"},
            {"id": 38, "vo_en": "Your body isn't working against you. Inside your head lives an ancient protector keeping you safe.", "vo_zh": "你的身体从未与你作对。你的头颅里，住着一位活了 300,000 年、尽职尽责守护你的远古卫士。"},
            {"id": 39, "vo_en": "Tonight, when you wake in the dark, stop fighting the night. Welcome the quiet watch, and let yourself breathe.", "vo_zh": "今晚如果在黑暗中醒来，别再同黑夜搏斗。接纳这份静谧的守夜时光，让身体自然呼吸。"},
            {"id": 40, "vo_en": "You aren't broken. You're simply human. Sleep well.", "vo_zh": "你没有坏掉。你只是一个真实的人类。晚安。"}
        ]
    },

    "how-to-stop-lifestyle-inflation": {
        "title": "How to Stop Lifestyle Inflation: The Hedonic Treadmill Trap",
        "preset": "long",
        "clips": [
            {"id": 1, "vo_en": "You remember the exact moment you got the alert: your salary just jumped by 20%.", "vo_zh": "你一定还清楚记得收到通知的那一刻：你的薪水刚刚上涨了整整 20%。"},
            {"id": 2, "vo_en": "You pulled out a napkin and did the math. With that extra $1,000 a month, you could finally build a solid wall of savings.", "vo_zh": "你在餐巾纸上飞快心算：每月多出这笔 $1,000，终于能给自己筑起坚不可摧的积蓄壁垒。"},
            {"id": 3, "vo_en": "12 months pass. You check your bank balance, and your jaw drops. Your savings haven't budged at all.", "vo_zh": "12 个月过去了。打开手机银行查看余额，你目瞪口呆：存款账户几乎纹丝未动。"},
            {"id": 4, "vo_en": "You didn't buy sports cars, luxury watches, or weekend trips. You just lived your regular life. So where did the money go?", "vo_zh": "你没有买豪车名表，也没有挥霍度假。你只是过着普通的日子。那些钱究竟流向了哪里？"},
            {"id": 5, "vo_en": "You blame your willpower. You tell yourself you're bad with money, and you promise to skip your daily coffee.", "vo_zh": "你痛骂自己意志薄弱、缺乏理财自制力，咬牙发誓要戒掉每天的精品咖啡。"},
            {"id": 6, "vo_en": "Here's the truth: lifestyle creep isn't a lack of discipline. It's a natural brain trap wired deep into human status instincts.", "vo_zh": "但客观真相是：消费膨胀不是道德缺陷，而是深嵌在人类神经回路里的演化地位算法。"},
            {"id": 7, "vo_en": "In 1971, researchers Philip Brickman and Donald Campbell discovered what economists call the hedonic treadmill.", "vo_zh": "1971 年，菲利普·布里克曼与唐纳德·坎贝尔发现了行为经济学的基石概念：享乐水车。"},
            {"id": 8, "vo_en": "Their findings were clear: as you make more money and buy nicer things, your expectations climb right along with them.", "vo_zh": "他们的研究结论毫不留情：当个人收入增加、拥有的物质升级，心理期望值也会完全同步水涨船高。"},
            {"id": 9, "vo_en": "The result is zero real boost in lasting joy. You run faster, spend more, and stay in the exact same emotional spot.", "vo_zh": "其结果是快乐净增值为零。你在水车上跑得越快、花得越多，最终依旧停留在情绪的原点。"},
            {"id": 10, "vo_en": "Think about what happens when you upgrade from a cramped old apartment to a bright new place with stone counters.", "vo_zh": "想象一下：从昏暗老旧的出租屋，搬进带石英台面和宽敞阳台的崭新现代公寓。"},
            {"id": 11, "vo_en": "For the first 7 days, walking in feels like checking into a luxury hotel. Good feelings wash over you every evening.", "vo_zh": "最初 7 天，推开家门就像住进五星级套房，强烈的满足感每晚充盈着脑海。"},
            {"id": 12, "vo_en": "By day 30, your brain adapts. The shiny counters and high ceilings blend into the background like ordinary wallpaper.", "vo_zh": "但到了第 30 天，大脑的感官适应全面接管。精美台面和奢华视野，迅速沦为视而不见的背景墙纸。"},
            {"id": 13, "vo_en": "What once felt like a special treat has become the bare minimum you need just to feel okay.", "vo_zh": "曾经令人惊艳的越级享受，在短短一个月内，退化成了维持及格心态的起步门槛。"},
            {"id": 14, "vo_en": "Here's the catch: moving up feels like a tiny high, but moving back down feels like physical pain.", "vo_zh": "演化在此设下了残酷的圈套：由俭入奢只是微醺，由奢入俭却会带来实打实的生理剧痛。"},
            {"id": 15, "vo_en": "Nobel winner Daniel Kahneman proved that the sting of losing something is twice as sharp as the joy of getting it.", "vo_zh": "诺奖得主丹尼尔·卡尼曼证实：失去所带来的痛苦冲击力，是等额收益快乐的两倍以上。"},
            {"id": 16, "vo_en": "Once your everyday spending climbs to a higher shelf, stepping down feels unbearable. The golden lock snaps shut.", "vo_zh": "一旦日常花销咬合进更高层级的卡槽，向后倒退就会引发剧烈痛苦。黄金棘轮嘎嗒锁死。"},
            {"id": 17, "vo_en": "Adapting explains your inner brain. But what drives the urge to spend in the first place? It's peer spending pressure.", "vo_zh": "适应机制解释了内在心理。但在现实中，真正推波助澜的外部推手是身边人群的支出连环施压。"},
            {"id": 18, "vo_en": "Economist Robert Frank showed that human satisfaction comes mainly from how we compare ourselves to people around us.", "vo_zh": "康奈尔经济学家罗伯特·弗兰克证实：人类的相对幸福感，绝大部分取决于身边同侪的参照标准。"},
            {"id": 19, "vo_en": "Most expensive purchases are status symbols. Their value comes from showing others that we belong to the pack.", "vo_zh": "绝大部分昂贵的开销属于面子消费，其核心效用就是向社交群体证明自己并未掉队。"},
            {"id": 20, "vo_en": "When top earners make more, they buy bigger houses. That shifts what feels normal for the group right behind them.", "vo_zh": "顶层高收入群体赚得更多时便购置更阔气的住宅，这悄然推高了紧随其后的次级群体的认知基准。"},
            {"id": 21, "vo_en": "That next group upgrades their cars and trips, which quietly resets the bar for everyone down the ladder.", "vo_zh": "次级群体被迫升级座驾与度假标准，层层下压，最终重新定义了中产阶层的正常开销底线。"},
            {"id": 22, "vo_en": "You never tell yourself: I want to copy my boss. You just look around and see takeout meals, gym passes, and brand-name carts.", "vo_zh": "你从不会在意识里默念“我要模仿老板”。你只是看到身边圈子都在喝精品燕麦奶、办健身私教。"},
            {"id": 23, "vo_en": "Without making a single big choice, your brain silently treats former luxuries as basic, everyday essentials.", "vo_zh": "无需经过任何严肃决策，潜意识早已悄无声息地将昔日的奢华点缀，重分类为生活必需品。"},
            {"id": 24, "vo_en": "Nobel winner Richard Thaler found another mental trap: we treat pay bumps like bonus prize money instead of lifetime wealth.", "vo_zh": "诺奖得主理查德·塞勒指出了另一项心智漏洞：我们总是把薪资上涨当成白捡的彩头，而非终生财富。"},
            {"id": 25, "vo_en": "We feel entitled to spend extra cash right away instead of putting it to work for our future freedom.", "vo_zh": "我们理所当然地认为多出来的钱应当立刻享用，却忘了把它转化为属于未来的人身自由。"},
            {"id": 26, "vo_en": "Without rules, spending always rises to match whatever money comes in.", "vo_zh": "帕金森定律在金钱领域冷酷生效：只要缺乏刚性阻力，支出必将野蛮膨胀直到吞噬全部收入。"},
            {"id": 27, "vo_en": "Make $50,000, save nothing. Make $100,000, save nothing. Push that to $200,000, and you're still one paycheck from panic.", "vo_zh": "年入 $50,000 存不下钱；涨到 $100,000 依然光盘；即便推高到 $200,000，一次意外失业照样让你陷入恐慌。"},
            {"id": 28, "vo_en": "High income is just how much cash moves through your hands. True wealth is how much freedom you have when you stop working.", "vo_zh": "高收入只代表经过你双手的过路现金流；真正的财富，是你停下劳动后所拥有的自由底气。"},
            {"id": 29, "vo_en": "In 1955, economist Robert Strotz proved the real cure: tie your future hands before temptation strikes.", "vo_zh": "1955 年，经济学家罗伯特·斯特罗茨指出了唯一解法：在诱惑到来前，提前锁死未来的手脚。"},
            {"id": 30, "vo_en": "Just like Ulysses tied himself to the mast to resist the sirens, you must remove spending choices ahead of time.", "vo_zh": "如同尤利西斯将自己绑在桅杆上抵御塞壬歌声，你必须提前剥夺未来的自己随意花钱的权力。"},
            {"id": 31, "vo_en": "Rule 1: The 50% Pay Bump Rule. When you get a raise or bonus, split it right down the middle.", "vo_zh": "法则一：50% 涨薪分流铁律。每当获得加薪或奖金，绝不允许全额消费，必须从正中间一劈为二。"},
            {"id": 32, "vo_en": "Trying to save 100% of a raise leads to burnout. Give yourself 50% to spend on whatever you want, totally guilt-free.", "vo_zh": "强行扣下 100% 的涨薪必然引发心理报复性反弹。大方划出 50% 用于提升生活，理直气壮地享受成果。"},
            {"id": 33, "vo_en": "But the other 50% must be moved automatically on day one, before it ever touches your everyday checking account.", "vo_zh": "但剩下的 50%，必须在工资到账的第一天由系统自动划扣，绝不给它流入日常消费卡的机会。"},
            {"id": 34, "vo_en": "If you never see that extra $500 in your balance, your brain easily adapts to living on the rest without feeling pinched.", "vo_zh": "只要那笔额外的 $500 从未在活期账户中露面，大脑就会极其自然地适应余下预算，毫无被剥夺感。"},
            {"id": 35, "vo_en": "Rule 2: The 72-Hour Waiting Gate. For any non-essential purchase over $100, enforce a strict 72-hour delay.", "vo_zh": "法则二：72 小时冲动熔断闸。对于任何超过 $100 的非刚需大额开销，强制执行 72 小时冷却期。"},
            {"id": 36, "vo_en": "Brain studies show that the sudden dopamine rush from wanting to buy something clears out in 72 hours.", "vo_zh": "脑神经研究表明：购物冲动激起的多巴胺突触风暴，在 72 小时后便会自然消退殆尽。"},
            {"id": 37, "vo_en": "In 2/3 of cases, once that chemical rush fades, the urge to buy completely disappears.", "vo_zh": "在高达 2/3 的真实情境中，当神经化学风暴停息，那份非买不可的执念就会彻底灰飞烟灭。"},
            {"id": 38, "vo_en": "Over 10 years, putting 50% of every raise into simple index funds builds a compounding engine that beats rising costs forever.", "vo_zh": "坚持 10 年将 50% 的涨薪滚入宽基指数，你将打造出一台永远跑赢通胀与生活成本的复利引擎。"},
            {"id": 39, "vo_en": "You beat the status trap not by living like a hermit, but by putting simple barriers between impulses and cash.", "vo_zh": "击碎地位陷阱绝非要过苦行僧般的清贫生活，而是在冲动情绪与真金白银之间筑起刚性屏障。"},
            {"id": 40, "vo_en": "The ultimate luxury isn't a sports car or a high-rise view. The ultimate luxury is waking up on a Tuesday with zero money stress.", "vo_zh": "终极的奢华绝非豪车名牌或高层全景；终极的奢华，是在周二清晨醒来时，内心毫无财务恐惧与重负。"}
        ]
    }
}


def find_matching_recipe(project_dir: str) -> Optional[Dict[str, Any]]:
    slug = os.path.basename(os.path.normpath(project_dir)).lower()
    for key, recipe in TOPIC_REFACTORS.items():
        if key in slug:
            return recipe
    return None


def refactor_project(project_dir: str, dry_run: bool = False, auto_tts: bool = False) -> int:
    project_dir = os.path.abspath(project_dir)
    manifest_path = os.path.join(project_dir, "manifest.json")
    script_en_path = os.path.join(project_dir, "script_en.txt")
    script_zh_path = os.path.join(project_dir, "script_zh.md")

    if not os.path.exists(manifest_path):
        print(f"[!] Error: manifest.json not found in {project_dir}")
        return 1

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    recipe = find_matching_recipe(project_dir)
    preset = recipe["preset"] if recipe else ("long" if len(manifest.get("clips", [])) > 20 else "standard")

    # 1. Baseline analysis
    orig_text = " ".join(c.get("spoken_en") or c.get("vo_en") or "" for c in manifest.get("clips", []))
    if not orig_text.strip() and os.path.exists(script_en_path):
        with open(script_en_path, "r", encoding="utf-8") as f:
            orig_text = f.read()

    baseline_report = analyze_script(orig_text, preset=preset)

    print(f"\n================ SCRIPT REFACTOR RUNNER ================")
    print(f"Project Directory: {project_dir}")
    print(f"Detected Preset  : {preset}")
    print(f"Baseline FRE     : {baseline_report['metrics']['fre']} (Grade: {baseline_report['metrics']['fkgl']})")

    # 2. Refactoring
    if recipe:
        recipe_clips = recipe["clips"]
        m_clips = manifest.get("clips", [])
        if len(recipe_clips) != len(m_clips):
            print(f"[!] Warning: Clip count mismatch (Recipe: {len(recipe_clips)}, Manifest: {len(m_clips)})")
        
        for r_clip in recipe_clips:
            cid = r_clip["id"]
            for mc in m_clips:
                if mc["id"] == cid:
                    mc["vo_en"] = r_clip["vo_en"]
                    mc["spoken_en"] = r_clip["vo_en"]
                    if "vo_zh" in r_clip:
                        mc["vo_zh"] = r_clip["vo_zh"]
                    if "title_zh" in r_clip:
                        mc["title_zh"] = r_clip["title_zh"]
                    break

        new_text = " ".join(c["vo_en"] for c in recipe_clips)
        new_zh_lines = [f"{c['id']}. {c.get('vo_zh', '')}" for c in recipe_clips]
    else:
        # Generic rule-based refactor
        print("[*] No custom recipe matched. Applying rule-based transformations...")
        m_clips = manifest.get("clips", [])
        for mc in m_clips:
            text = mc.get("spoken_en") or mc.get("vo_en") or ""
            # contractions
            for pat, sub in UNCONTRACTED_PATTERNS:
                rep_w = sub.split(" / ")[0]
                text = re.sub(pat, rep_w, text, flags=re.IGNORECASE)
            # numerals
            for pat, sub in SPELLED_NUMERAL_PATTERNS:
                rep_w = sub.split(",")[0].strip()
                text = re.sub(pat, rep_w, text, flags=re.IGNORECASE)
            # jargon
            for pat, sub in ACADEMIC_JARGON_PATTERNS:
                rep_w = sub.split(" / ")[0].strip()
                text = re.sub(pat, rep_w, text, flags=re.IGNORECASE)
            mc["vo_en"] = text
            mc["spoken_en"] = text
        new_text = " ".join(c["vo_en"] for c in m_clips)
        new_zh_lines = []

    # 3. Validation
    target_report = analyze_script(new_text, preset=preset)
    print(f"Refactored FRE   : {target_report['metrics']['fre']} (Grade: {target_report['metrics']['fkgl']})")
    print(f"Quality CI Passed: {'[YES] 🟢' if target_report['pass'] else '[NO] 🔴'}")
    print(f"--------------------------------------------------------")
    print(f"{'Metric':<22} | {'Before':<10} | {'After':<10} | {'Target':<20} | {'Status'}")
    print(f"--------------------------------------------------------")

    diff_fre = target_report['metrics']['fre'] - baseline_report['metrics']['fre']
    diff_fkgl = target_report['metrics']['fkgl'] - baseline_report['metrics']['fkgl']
    
    print(f"{'FRE Reading Ease':<22} | {baseline_report['metrics']['fre']:<10} | {target_report['metrics']['fre']:<10} | {'>= 65.0':<20} | {'✓' if target_report['gates']['fre_reading_ease']['passed'] else '✗'}")
    print(f"{'FKGL Grade Level':<22} | {baseline_report['metrics']['fkgl']:<10} | {target_report['metrics']['fkgl']:<10} | {'3.8 - 7.5':<20} | {'✓' if target_report['gates']['fkgl_grade_level']['passed'] else '✗'}")
    print(f"{'Complex Words %':<22} | {baseline_report['metrics']['complex_ratio']:<10} | {target_report['metrics']['complex_ratio']:<10} | {'<= 12.0%':<20} | {'✓' if target_report['gates']['complex_words_ratio']['passed'] else '✗'}")
    print(f"{'Academic Jargon':<22} | {str(baseline_report['gates']['academic_jargon_hits']['val'])[:10]:<10} | {str(target_report['gates']['academic_jargon_hits']['val']):<10} | {'0 hits':<20} | {'✓' if target_report['gates']['academic_jargon_hits']['passed'] else '✗'}")
    print(f"{'Uncontracted Forms':<22} | {str(baseline_report['gates']['uncontracted_forms']['val'])[:10]:<10} | {str(target_report['gates']['uncontracted_forms']['val']):<10} | {'0 hits':<20} | {'✓' if target_report['gates']['uncontracted_forms']['passed'] else '✗'}")
    print(f"{'Spelled Numerals':<22} | {str(baseline_report['gates']['spelled_symbols_gate']['val'])[:10]:<10} | {str(target_report['gates']['spelled_symbols_gate']['val']):<10} | {'0 hits':<20} | {'✓' if target_report['gates']['spelled_symbols_gate']['passed'] else '✗'}")
    print(f"========================================================\n")

    if not target_report["pass"]:
        print("[!] Refactored script failed quality gates. Aborting file write.")
        return 1

    if dry_run:
        print("[*] Dry run mode active: No files modified.")
        return 0

    # 4. Atomic Write with Backup
    shutil.copyfile(manifest_path, manifest_path + ".bak")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(f"[+] Saved updated {manifest_path} (backup: .bak)")

    if os.path.exists(script_en_path) or recipe:
        if os.path.exists(script_en_path):
            shutil.copyfile(script_en_path, script_en_path + ".bak")
        with open(script_en_path, "w", encoding="utf-8") as f:
            f.write(new_text + "\n")
        print(f"[+] Saved updated {script_en_path}")

    # Format rich bilingual markdown
    bilingual_path = os.path.join(project_dir, "script_bilingual.md")
    bilingual_lines = [
        f"# {manifest.get('title', 'Video Essay')} (中英双语对照脚本)\n",
        f"> **预估时长**: {target_report['metrics']['est_duration']} | **英文总词数**: {target_report['metrics']['total_words']} | **FRE 易读性**: {target_report['metrics']['fre']} | **FKGL 年级**: {target_report['metrics']['fkgl']}\n",
        "---\n"
    ]
    for mc in manifest.get("clips", []):
        cid = mc["id"]
        title_zh = mc.get("title_zh") or mc.get("text_stamp_zh") or mc.get("title") or f"Shot {cid}"
        vo_en = mc.get("spoken_en") or mc.get("vo_en") or ""
        vo_zh = mc.get("vo_zh") or mc.get("narration_zh") or ""
        bilingual_lines.append(f"### 镜头 {cid:02d} [{title_zh}]\n- **EN**: {vo_en}\n- **ZH**: {vo_zh}\n")

    bilingual_content = "\n".join(bilingual_lines)
    with open(bilingual_path, "w", encoding="utf-8") as f:
        f.write(bilingual_content)
    print(f"[+] Saved bilingual script: {bilingual_path}")

    if os.path.exists(script_zh_path) or recipe:
        if os.path.exists(script_zh_path):
            shutil.copyfile(script_zh_path, script_zh_path + ".bak")
        with open(script_zh_path, "w", encoding="utf-8") as f:
            f.write(bilingual_content)
        print(f"[+] Synced bilingual content to {script_zh_path}")

    # 5. Optional TTS + Timing Re-synthesis
    if auto_tts and manifest.get("asset_type") == "video":
        print(f"\n[*] Triggering Orin TTS synthesis and timing update...")
        cmd = [sys.executable, "tools/synth_manifest_tts.py", "--project", project_dir, "--force"]
        res = subprocess.run(cmd)
        if res.returncode != 0:
            print("[!] TTS Synthesis failed.")
            return res.returncode
        print("[+] TTS and timing successfully synchronized!")

    return 0


def main():
    parser = argparse.ArgumentParser(description="Plain English & Chinese Script Refactor Tool")
    parser.add_argument("project_dir", help="Path to project directory containing manifest.json")
    parser.add_argument("--dry-run", action="store_true", help="Report without modifying files")
    parser.add_argument("--tts", action="store_true", help="Automatically resynthesize Orin TTS and re-time")
    args = parser.parse_args()

    sys.exit(refactor_project(args.project_dir, dry_run=args.dry_run, auto_tts=args.tts))


if __name__ == "__main__":
    main()
