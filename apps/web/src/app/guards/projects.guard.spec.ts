/**
 * Spec for `projectsGuard`: /projects matches only while projects are
 * available. The capabilities the app already loaded decide; with none, the
 * guard asks the gateway once; a failed call, or a gateway that predates
 * projects, sends the visitor to the chat.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import {
  type PartialMatchRouteSnapshot,
  type Route,
  Router,
  type UrlSegment,
  UrlTree,
  provideRouter,
} from '@angular/router';
import type { CapabilitiesResponse, ProjectsCapability } from '@polder-ai/shared-types';
import { type Observable, of, throwError } from 'rxjs';

import { ApiService } from '../services/api.service';
import { CapabilitiesService } from '../services/capabilities.service';
import { projectsGuard } from './projects.guard';

const AVAILABLE: ProjectsCapability = {
  available: true,
  maxFileSizeMb: 25,
  allowedExtensions: ['pdf'],
};

describe('projectsGuard', () => {
  let asked: number;

  /** The guard's verdict: true, or the URL it redirects to. */
  async function run(
    loaded: CapabilitiesResponse,
    fresh: Observable<CapabilitiesResponse> = of({}),
  ): Promise<true | string> {
    asked = 0;
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideRouter([]),
        { provide: CapabilitiesService, useValue: { capabilities: signal(loaded) } },
        {
          provide: ApiService,
          useValue: {
            getCapabilities: () => {
              asked++;
              return fresh;
            },
          },
        },
      ],
    });
    const verdict = await TestBed.runInInjectionContext(() =>
      projectsGuard({} as Route, [] as UrlSegment[], {} as PartialMatchRouteSnapshot),
    );
    if (verdict === true) {
      return true;
    }
    expect(verdict).toBeInstanceOf(UrlTree);
    return TestBed.inject(Router).serializeUrl(verdict as UrlTree);
  }

  it('lets the visitor in when the loaded capabilities say projects are available', async () => {
    expect(await run({ projects: AVAILABLE })).toBe(true);
    expect(asked).toBe(0);
  });

  it('sends the visitor to the chat when the loaded capabilities say they are not', async () => {
    expect(await run({ projects: { ...AVAILABLE, available: false } })).toBe('/');
    expect(asked).toBe(0);
  });

  it('asks the gateway once when nothing is loaded yet, and follows its answer', async () => {
    expect(await run({}, of({ projects: AVAILABLE }))).toBe(true);
    expect(asked).toBe(1);
  });

  it('sends the visitor to the chat when the gateway has no projects entry', async () => {
    expect(await run({}, of({}))).toBe('/');
    expect(asked).toBe(1);
  });

  it('sends the visitor to the chat when the gateway cannot be asked', async () => {
    expect(
      await run(
        {},
        throwError(() => new Error('down')),
      ),
    ).toBe('/');
  });
});
