// The Cite button and the citation cards copy text built by the generators in
// citationStyles. Each style joins names, title, venue and year with its own
// punctuation; none of it may double up or dangle when a part is short, ends
// in punctuation of its own, or is missing.

import assert from "node:assert/strict";
import { test } from "node:test";

import { citationStyles, PaperBase } from "./paperUtils";

function cite(style: string, paper: Partial<PaperBase>): string {
    const found = citationStyles.find((s) => s.name === style);
    assert.ok(found, `no citation style named ${style}`);
    return found.generator({ id: "p1", ...paper });
}

const ALL_STYLES = citationStyles.map((s) => s.name);

const attention: Partial<PaperBase> = {
    title: "Attention Is All You Need",
    authors: ["Ashish Vaswani", "Noam M Shazeer"],
    created_at: "2017-06-12",
    journal: "NeurIPS",
};

test("IEEE gives one full stop per initial", () => {
    assert.equal(
        cite("IEEE", attention),
        'A. Vaswani, N. M. Shazeer, "Attention Is All You Need," *NeurIPS*, 2017.',
    );
});

test("a single name has no stray punctuation in any style", () => {
    const paper = { ...attention, authors: ["OpenAI"] };
    assert.deepEqual(
        Object.fromEntries(ALL_STYLES.map((s) => [s, cite(s, paper)])),
        {
            "MLA 9th Edition": 'OpenAI. "Attention Is All You Need." *NeurIPS*, 2017.',
            "Harvard": "OpenAI (2017). *Attention Is All You Need*. NeurIPS.",
            "AAA": 'OpenAI 2017. "Attention Is All You Need." *NeurIPS*.',
            "IEEE": 'OpenAI, "Attention Is All You Need," *NeurIPS*, 2017.',
            "AMA 11th Edition": "OpenAI. Attention Is All You Need. *NeurIPS*. 2017.",
            "Chicago 17th (Author-Date)": 'OpenAI. 2017. "Attention Is All You Need." *NeurIPS*.',
            "APA 7th Edition": "OpenAI (2017). *Attention Is All You Need*. NeurIPS.",
            "BibTeX":
                "@article{openai2017,\n  author = {OpenAI},\n  title = {Attention Is All You Need},\n  journal = {NeurIPS},\n  year = {2017}\n}",
        },
    );
});

test("a single name among others keeps its neighbours' formatting", () => {
    const paper = { ...attention, authors: ["Ashish Vaswani", "OpenAI"] };
    assert.equal(
        cite("IEEE", paper),
        'A. Vaswani, OpenAI, "Attention Is All You Need," *NeurIPS*, 2017.',
    );
    assert.equal(
        cite("APA 7th Edition", paper),
        "Vaswani, A. & OpenAI (2017). *Attention Is All You Need*. NeurIPS.",
    );
});

test("an author list ending in a full stop is not given another", () => {
    const many = { ...attention, authors: ["John A. Smith", "Jane Doe", "Ann Lee"] };
    assert.equal(
        cite("MLA 9th Edition", many),
        'Smith, John A., et al. "Attention Is All You Need." *NeurIPS*, 2017.',
    );
    const initial = { ...attention, authors: ["Jane Doe", "John A."] };
    assert.equal(
        cite("Chicago 17th (Author-Date)", initial),
        'Doe, Jane and John A. 2017. "Attention Is All You Need." *NeurIPS*.',
    );
    const seven = { ...attention, authors: ["A B", "C D", "E F", "G H", "I J", "K L", "M N"] };
    assert.equal(
        cite("AMA 11th Edition", seven),
        "B A, D C, F E, et al. Attention Is All You Need. *NeurIPS*. 2017.",
    );
});

test("a title ending in ?, ! or . gets no added full stop or comma", () => {
    for (const end of ["?", "!", "."]) {
        const title = `What Is Deep Learning${end}`;
        const paper = { ...attention, title };
        for (const style of ALL_STYLES) {
            const text = cite(style, paper);
            assert.ok(text.includes(title), `${style}: ${text}`);
            for (const after of [".", ",", "*.", '".', '",']) {
                assert.ok(!text.includes(title + after), `${style}: ${text}`);
            }
        }
    }
    assert.equal(
        cite("IEEE", { ...attention, title: "What Is Deep Learning?" }),
        'A. Vaswani, N. M. Shazeer, "What Is Deep Learning?" *NeurIPS*, 2017.',
    );
    assert.equal(
        cite("MLA 9th Edition", { ...attention, title: "What Is Deep Learning?" }),
        'Vaswani, Ashish and Noam M Shazeer. "What Is Deep Learning?" *NeurIPS*, 2017.',
    );
});

test("no style produces two full stops in a row", () => {
    const papers: Partial<PaperBase>[] = [
        { ...attention, authors: ["John A. Smith", "Jane Doe", "Ann Lee"], title: "Done." },
        { ...attention, authors: ["A B", "C D", "E F", "G H", "I J", "K L", "M N"] },
        { ...attention, created_at: undefined },
        { ...attention, created_at: undefined, doi: "10.1/x" },
    ];
    for (const paper of papers) {
        for (const style of ALL_STYLES) {
            const text = cite(style, paper).replace(/[*"]/g, "");
            assert.ok(!text.includes(".."), `${style}: ${text}`);
        }
    }
});

test("a paper without a publication date is cited as n.d.", () => {
    const undated = { ...attention, created_at: undefined };
    assert.equal(
        cite("MLA 9th Edition", undated),
        'Vaswani, Ashish and Noam M Shazeer. "Attention Is All You Need." *NeurIPS*, n.d.',
    );
    assert.equal(
        cite("IEEE", undated),
        'A. Vaswani, N. M. Shazeer, "Attention Is All You Need," *NeurIPS*, n.d.',
    );
    assert.equal(
        cite("APA 7th Edition", undated),
        "Vaswani, A. & Shazeer, N. M. (n.d.). *Attention Is All You Need*. NeurIPS.",
    );
});

test("BibTeX leaves out the year when it is unknown", () => {
    assert.equal(
        cite("BibTeX", { ...attention, created_at: undefined }),
        "@article{vaswani,\n  author = {Vaswani, Ashish and Shazeer, Noam M},\n  title = {Attention Is All You Need},\n  journal = {NeurIPS}\n}",
    );
    assert.equal(
        cite("BibTeX", { title: "T" }),
        "@article{unknown,\n  title = {T}\n}",
    );
});

test("names separated by several spaces cite as if by one", () => {
    const spaced = { ...attention, authors: ["  Ashish   Vaswani ", "Noam \t M  Shazeer"] };
    for (const style of ALL_STYLES) {
        assert.equal(cite(style, spaced), cite(style, attention), style);
    }
});

test("citations that were already right are unchanged", () => {
    assert.equal(
        cite("MLA 9th Edition", attention),
        'Vaswani, Ashish and Noam M Shazeer. "Attention Is All You Need." *NeurIPS*, 2017.',
    );
    assert.equal(
        cite("Harvard", { ...attention, doi: "10.1/x" }),
        "Vaswani, A., Shazeer, N. M. (2017). *Attention Is All You Need*. NeurIPS. DOI: 10.1/x.",
    );
    assert.equal(
        cite("AMA 11th Edition", attention),
        "Vaswani A, Shazeer NM. Attention Is All You Need. *NeurIPS*. 2017.",
    );
    assert.equal(
        cite("BibTeX", attention),
        "@article{vaswani2017,\n  author = {Vaswani, Ashish and Shazeer, Noam M},\n  title = {Attention Is All You Need},\n  journal = {NeurIPS},\n  year = {2017}\n}",
    );
});
