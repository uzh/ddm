import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import JSZip from 'jszip';
import {
  createDonationZip,
  getBlueprintDataFilename,
  MANIFEST_FILENAME,
  SUBMISSION_FAILED_LOG_TYPE,
  useDataSubmitter
} from '@uploader/composables/useDataSubmitter';
import { PostData } from '@uploader/types/PostData';
import { UploaderOutcome } from '@uploader/types/UploaderOutcome';

// In the jsdom test environment, TextEncoder returns a Uint8Array of another
// realm, which JSZip does not recognize as a Uint8Array. Copy the result of
// the native encoder to a Uint8Array of the realm the tests are executed in.
const NativeTextEncoder = TextEncoder;
class RealmSafeTextEncoder {
  encode(input?: string): Uint8Array {
    return new Uint8Array(new NativeTextEncoder().encode(input));
  }
}

beforeEach(() => {
  vi.stubGlobal('TextEncoder', RealmSafeTextEncoder);
});

async function readZip(blob: Blob): Promise<Record<string, any>> {
  const zip = await JSZip.loadAsync(blob);
  const content: Record<string, any> = {};
  for (const name of Object.keys(zip.files)) {
    content[name] = JSON.parse(await zip.file(name).async('string'));
  }
  return content;
}

describe('createDonationZip', () => {
  it('writes a manifest and one data file per blueprint', async () => {
    const postData: PostData = {
      1: { consent: true, extractedData: [{ name: 'Alice' }, { name: 'Zoë 😀' }], status: 'success' },
      2: { consent: false, extractedData: [], status: 'success' }
    };

    const content = await readZip(await createDonationZip(postData));

    expect(Object.keys(content).sort()).toEqual(['blueprint_1.json', 'blueprint_2.json', MANIFEST_FILENAME]);
    expect(content[MANIFEST_FILENAME]).toEqual({
      1: { consent: true, status: 'success' },
      2: { consent: false, status: 'success' }
    });
    expect(content[getBlueprintDataFilename(1)]).toEqual([{ name: 'Alice' }, { name: 'Zoë 😀' }]);
    expect(content[getBlueprintDataFilename(2)]).toEqual([]);
  });

  it('encodes characters outside the BMP as valid UTF-8 wherever they are located', async () => {
    // JSZip encodes strings in chunks of 16384 characters. An emoji whose two
    // surrogates are separated by a chunk boundary must not be corrupted.
    const chunkSize = 16384;
    for (const offset of [0, 1, 2, 3]) {
      const text = 'x'.repeat(chunkSize - 10 + offset) + '😀 ä'.repeat(3 * chunkSize);
      const postData: PostData = {
        1: { consent: true, extractedData: [{ text: text }], status: 'success' }
      };

      const zip = await JSZip.loadAsync(await createDonationZip(postData));
      const bytes = await zip.file(getBlueprintDataFilename(1)).async('uint8array');

      const expected = new NativeTextEncoder().encode(JSON.stringify([{ text: text }]));
      expect(bytes.length).toEqual(expected.length);
      const decoded = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
      expect(JSON.parse(decoded)).toEqual([{ text: text }]);
    }
  });

  it('does not include extracted data in the manifest', async () => {
    const postData: PostData = {
      7: { consent: true, extractedData: [{ secret: 'value' }], status: 'success' }
    };

    const content = await readZip(await createDonationZip(postData));

    expect(JSON.stringify(content[MANIFEST_FILENAME])).not.toContain('secret');
    expect(content[MANIFEST_FILENAME][7]).not.toHaveProperty('extractedData');
  });
});

function getUploaderOutcomes() {
  return ref<Record<number, UploaderOutcome>>({
    10: {
      uploaderName: 'Uploader',
      blueprintNames: { 1: 'Blueprint A', 2: 'Blueprint B' },
      consentMap: { 1: true, 2: false },
      uploaderState: 'success',
      blueprintStates: {
        1: { state: 'success', i18nState: null, errorsToDisplay: [] },
        2: { state: 'success', i18nState: null, errorsToDisplay: [] }
      },
      extractionOutcome: {
        1: { blueprintId: 1, extractedData: [{ name: 'Alice' }] },
        2: { blueprintId: 2, extractedData: [{ name: 'Bob' }] }
      }
    } as unknown as UploaderOutcome
  });
}

describe('useDataSubmitter', () => {
  const SUBMIT_URL = '/submit';
  const EXCEPTION_URL = '/exceptions';
  // The URL of the next step only differs in its fragment from the current
  // URL, as jsdom does not implement navigation to other documents.
  const NEXT_STEP_URL = `${window.location.origin}${window.location.pathname}#next-step`;

  let postedBlob: Blob | null = null;
  let submitResponse: () => Promise<Partial<Response>>;
  let logResponses: Array<() => Promise<Partial<Response>>>;
  let postedLogs: any[];

  beforeEach(() => {
    postedBlob = null;
    postedLogs = [];
    submitResponse = async () => ({ redirected: true, url: NEXT_STEP_URL, ok: true, status: 200 });
    logResponses = [];
    document.body.innerHTML = '<form id="uploader-form"><input type="hidden" name="csrfmiddlewaretoken" value="token"></form>';
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: { body: any }) => {
      if (url === EXCEPTION_URL) {
        postedLogs.push(JSON.parse(init.body));
        const next = logResponses.shift();
        return next ? next() : { ok: true, status: 201 };
      }
      postedBlob = init.body.get('post_data') as Blob;
      return submitResponse();
    }));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.location.hash = '';
  });

  it('submits the extracted data of consented blueprints only', async () => {
    const { submitDonation } = useDataSubmitter(getUploaderOutcomes(), SUBMIT_URL);
    expect(await submitDonation()).toBe(true);

    expect(postedBlob).not.toBeNull();
    const content = await readZip(postedBlob);
    expect(content[MANIFEST_FILENAME]).toEqual({
      1: { consent: true, status: 'success' },
      2: { consent: false, status: 'success' }
    });
    expect(content[getBlueprintDataFilename(1)]).toEqual([{ name: 'Alice' }]);
    expect(content[getBlueprintDataFilename(2)]).toEqual([]);
  });

  it('follows the redirect to the next step after a successful submission', async () => {
    const { submitDonation, submitting, submissionFailed } = useDataSubmitter(
      getUploaderOutcomes(), SUBMIT_URL, EXCEPTION_URL, [0]);

    expect(await submitDonation()).toBe(true);

    expect(window.location.hash).toBe('#next-step');
    expect(submitting.value).toBe(false);
    expect(submissionFailed.value).toBe(false);
    expect(postedLogs).toEqual([]);
  });

  it('reports a failure if the server does not redirect to the next step', async () => {
    submitResponse = async () => ({ redirected: false, ok: false, status: 502, statusText: 'Bad Gateway' });
    const { submitDonation, submitting, submissionFailed } = useDataSubmitter(
      getUploaderOutcomes(), SUBMIT_URL, EXCEPTION_URL, [0]);

    expect(await submitDonation()).toBe(false);

    expect(window.location.hash).toBe('');
    expect(submitting.value).toBe(false);
    expect(submissionFailed.value).toBe(true);
    await vi.waitFor(() => expect(postedLogs.length).toBe(1));
    expect(postedLogs[0].status_code).toBe(SUBMISSION_FAILED_LOG_TYPE);
    expect(postedLogs[0].raised_by).toBe('client');
    expect(postedLogs[0].message).toContain('502 Bad Gateway');
    expect(postedLogs[0].message).toMatch(/Size of the submitted ZIP file: \d+\.\d MiB\./);
    // The server records the entry with its own time.
    expect(postedLogs[0]).not.toHaveProperty('date');
  });

  it('reports a failure if the request does not reach the server', async () => {
    submitResponse = async () => { throw new TypeError('Failed to fetch'); };
    const { submitDonation, submissionFailed } = useDataSubmitter(
      getUploaderOutcomes(), SUBMIT_URL, EXCEPTION_URL, [0]);

    expect(await submitDonation()).toBe(false);

    expect(submissionFailed.value).toBe(true);
    await vi.waitFor(() => expect(postedLogs.length).toBe(1));
    expect(postedLogs[0].message).toContain('TypeError: Failed to fetch');
  });

  it('repeats the report of a failure until the server accepts it', async () => {
    submitResponse = async () => ({ redirected: false, ok: false, status: 502, statusText: 'Bad Gateway' });
    logResponses = [
      async () => { throw new TypeError('Failed to fetch'); },
      async () => ({ ok: false, status: 503 }),
    ];
    const { submitDonation } = useDataSubmitter(
      getUploaderOutcomes(), SUBMIT_URL, EXCEPTION_URL, [0, 1, 1, 1]);

    await submitDonation();

    await vi.waitFor(() => expect(postedLogs.length).toBe(3));
    // No further attempts once the report was accepted.
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(postedLogs.length).toBe(3);
  });

  it('only prepares the donation once the overlay could be rendered', async () => {
    const renderCallbacks: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      renderCallbacks.push(callback);
      return renderCallbacks.length;
    });
    const serialize = vi.fn(() => ({ name: 'Alice' }));
    const uploaderOutcomes = getUploaderOutcomes();
    uploaderOutcomes.value[10].extractionOutcome[1].extractedData = [{ toJSON: serialize }];
    const { submitDonation, submitting } = useDataSubmitter(uploaderOutcomes, SUBMIT_URL);

    const submission = submitDonation();
    await nextTick();
    await Promise.resolve();

    expect(submitting.value).toBe(true);
    expect(renderCallbacks.length).toBe(1);
    expect(serialize).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();

    renderCallbacks.forEach(callback => callback(0));
    expect(await submission).toBe(true);
    expect(serialize).toHaveBeenCalled();
    expect(await readZip(postedBlob)).toHaveProperty(getBlueprintDataFilename(1), [{ name: 'Alice' }]);
  });

  it('submits the donation even if the page is not rendered (e.g., hidden tab)', async () => {
    vi.stubGlobal('requestAnimationFrame', () => 0);
    const { submitDonation } = useDataSubmitter(getUploaderOutcomes(), SUBMIT_URL);

    expect(await submitDonation()).toBe(true);
    expect(postedBlob).not.toBeNull();
  });

  it('resets the failure state when the donation is submitted again', async () => {
    submitResponse = async () => ({ redirected: false, ok: false, status: 502, statusText: 'Bad Gateway' });
    const { submitDonation, submissionFailed } = useDataSubmitter(
      getUploaderOutcomes(), SUBMIT_URL, EXCEPTION_URL, [0]);
    await submitDonation();
    expect(submissionFailed.value).toBe(true);

    submitResponse = async () => ({ redirected: true, url: NEXT_STEP_URL, ok: true, status: 200 });
    expect(await submitDonation()).toBe(true);
    expect(submissionFailed.value).toBe(false);
  });
});
