/**
 * Tests for the inventory-question matcher (#455): the English and Dutch overview phrasings it
 * recognizes, with case and spacing tolerance, and the content, count, and identity questions
 * that must keep fusion's relevance gate.
 */

import { isInventoryQuestion } from './inventory-intent';

describe('isInventoryQuestion()', () => {
  it.each([
    // The question of the issue, verbatim.
    'Geef een lijst van alle documenten met één zin per document',
    // English
    'List all documents in this project with one sentence each',
    'Summarize each document in one sentence.',
    'Give me an overview of the files',
    'Describe every file in a sentence',
    'one line per file, please',
    'Which documents are in this project?',
    'Which files are there?',
    'What files do I have?',
    'Give me a list of all documents',
    'LIST   ALL\tTHE DOCUMENTS',
    // Dutch
    'Geef een overzicht van de bestanden',
    'Overzicht van alle documenten',
    'Vat elk document samen in één zin.',
    'Beschrijf ieder bestand',
    'Geef per document één regel',
    'Welke documenten zitten in dit project?',
    'welke bestanden heb ik',
    'Noem alle bestanden',
    'Maak een samenvatting van alle documenten',
  ])('recognizes %j', (question) => {
    expect(isInventoryQuestion(question)).toBe(true);
  });

  it.each([
    'Wat staat er in het contract over opzegtermijnen?',
    'what is the name of the document',
    'Hoe heet het document?',
    'Which document mentions the budget?',
    'Which documents mention the budget?',
    'What is the budget?',
    'Summarize the documentation',
    'Is dit bestand volledig?',
    'Wat is de opzegtermijn per maand?',
    // Content questions scoped to all documents or to each one keep the gate.
    'What is the deadline in all documents?',
    'What do they say about GDPR across all documents?',
    'Wat staat er over de deadline in alle documenten?',
    'Does each file mention GDPR?',
    'Wat is de opzegtermijn per document?',
    'What does every file say about the deadline?',
    'Wat zegt ieder bestand over de planning?',
    // Count questions are not overviews.
    'How many documents are there?',
    'Hoeveel documenten zijn er?',
    // Identity questions are answered before retrieval, never as an overview.
    'What is your name?',
    'Who are you?',
    'Hoe heet je?',
    'Wie ben jij?',
    '',
  ])('leaves %j to the relevance gate', (question) => {
    expect(isInventoryQuestion(question)).toBe(false);
  });
});
