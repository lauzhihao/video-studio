import re
import math

def count_syllables(word: str) -> int:
    word = word.lower()
    if len(word) <= 3:
        return 1
    word = re.sub(r'(?:[^laeiouy]|ed|es|e)$', '', word)
    word = re.sub(r'^y', '', word)
    syllables = len(re.findall(r'[aeiouy]{1,2}', word))
    return max(1, syllables)

def evaluate(text):
    words = re.findall(r"\b[a-zA-Z0-9\'%-]+\b", text)
    sentences = [s.strip() for s in re.split(r'[.?!]+', text) if s.strip()]
    total_words = len(words)
    total_sentences = len(sentences)
    if total_words == 0 or total_sentences == 0:
        return {}
    total_syllables = sum(count_syllables(w) for w in words)
    asl = total_words / total_sentences
    asw = total_syllables / total_words
    fkgl = 0.39 * asl + 11.8 * asw - 15.59
    fre = 206.835 - (1.015 * asl) - (84.6 * asw)
    complex_words = [w for w in words if count_syllables(w) >= 3]
    complex_ratio = len(complex_words) / total_words
    
    lens = [len(re.findall(r"\b[a-zA-Z0-9\'-]+\b", s)) for s in sentences]
    mean_l = sum(lens) / len(lens)
    var = sum((l - mean_l)**2 for l in lens) / len(lens)
    cv = math.sqrt(var) / mean_l if mean_l > 0 else 0
    
    return {
        "words": total_words,
        "sentences": total_sentences,
        "asl": round(asl, 2),
        "asw": round(asw, 2),
        "fkgl": round(fkgl, 2),
        "fre": round(fre, 2),
        "complex_ratio": round(complex_ratio * 100, 1),
        "cv": round(cv, 2)
    }

print("Evaluator helper ready.")
