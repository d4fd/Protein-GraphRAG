"""Decision labels and bounded source chunks."""

MODEL = 'perplexity/pplx-decider-v1.3:free'
CATEGORIES = {'absent': 'Neither the target nor a homologue appears in the text, or they appear only in the reference list.',
              'mentioned': 'Named only, with nothing stated about it: in a list of names, a strain genotype or a plasmid name.',
              'claim': 'The paper states something about it (a property, function, interaction or result), whether its own or cited, including measuring it as one readout among many (omics fold-change, differentially expressed gene, screen hit, validation marker).',
              'studied': "The paper's own work is designed around it: deletion, overexpression, tagging, localization, mutation, purification or a focused computational analysis."}


def parts(regions, limit):
    # UTF-8 byte length is a conservative token upper bound for byte tokenizers.
    chunks, current = [], ''
    for r in regions:
        text = '[' + r['kind'] + ': ' + r['section'] + ']\n' + r['text'] + '\n'
        if len(text.encode()) > limit:
            raise RuntimeError('Single section exceeds byte budget; lower-level splitting requires review')
        if current and len((current + text).encode()) > limit:
            chunks.append(current)
            current = ''
        current += text
    if current:
        chunks.append(current)
    return chunks
