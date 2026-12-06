// A citation's quote is the model's rendering of a passage; the page is the
// PDF's. The two are compared after normalization, which has to erase every
// difference that is only typography.

import assert from "node:assert/strict";
import { test } from "node:test";

import { findTextPages } from "./findTextPosition";
import { normalizeForSearch } from "./textNormalization";

// A pdf.js document, reduced to what page lookup reads: each page is the
// list of text items its text layer holds.
function pdfDocument(...pages: string[][]) {
	return {
		numPages: pages.length,
		getPage: async (pageNumber: number) => ({
			getTextContent: async () => ({
				items: pages[pageNumber - 1].map((str) => ({ str })),
			}),
		}),
	};
}

test("a quote matches its passage across typographic differences", () => {
	// As the PDF holds it: ligatures, curly quotes, a Greek letter, a dash.
	const passage =
		"The e\ufb03cient work\ufb02ow \u2014 with \u03c3 \u2264 0.5 \u2014 is \u201Crobust\u201D to noise.";
	// As the model quotes it, in its own double quotes, with LaTeX for math.
	const quote = '"The efficient workflow - with \\sigma \\leq 0.5 - is "robust" to noise."';

	assert.equal(normalizeForSearch(quote), normalizeForSearch(passage));
});

test("math the model writes in LaTeX matches the symbols on the page", () => {
	// \in opens \infty, and \varepsilon names the letter the page holds as ε.
	assert.equal(
		normalizeForSearch("for n \\in S, as n \\to \\infty, \\varepsilon \\approx 0"),
		normalizeForSearch("for n ∈ S, as n → ∞, ε ≈ 0")
	);
});

test("a quote is found on the page that holds it, as it is stored", async () => {
	const pdf = pdfDocument(
		["Scaling Laws", "We study accuracy at scale."],
		["Results.", "We found that accuracy", "rises with model size.", "See Table 2."]
	);
	// A stored reference keeps the quotation marks the model wrote around it,
	// and the passage runs across the page's text items.
	const reference = '"We found that accuracy rises with model size."';

	assert.deepEqual(await findTextPages(reference, pdf), [2]);
});

test("a quote is found where the text layer splits words apart", async () => {
	// Kerned or justified text reaches the text layer in fragments.
	const pdf = pdfDocument(["The e", "ffi", "cient work", "flow is robust."]);

	assert.deepEqual(await findTextPages("the efficient workflow", pdf), [1]);
});

test("the page a citation points at is searched first", async () => {
	const repeated = ["Accuracy rises with model size."];
	const pdf = pdfDocument(repeated, ["Unrelated."], repeated);

	assert.deepEqual(await findTextPages("accuracy rises with model size", pdf, 3), [3, 1]);
});

test("a quote on no page, or too short to mean anything, matches nothing", async () => {
	const pdf = pdfDocument(["Accuracy rises with model size."]);

	assert.deepEqual(await findTextPages("accuracy falls with model size", pdf), []);
	assert.deepEqual(await findTextPages('"a."', pdf), []);
});
