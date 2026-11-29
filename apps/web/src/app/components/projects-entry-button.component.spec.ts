/**
 * Spec for the projects entry button of the chat header: shown, with a name
 * and a tooltip, only while the capabilities say projects are available; it
 * links to /projects.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import type { CapabilitiesResponse } from '@polder-ai/shared-types';

import { CapabilitiesService } from '../services/capabilities.service';
import { ProjectsEntryButtonComponent } from './projects-entry-button.component';

function render(caps: CapabilitiesResponse): HTMLElement {
  TestBed.configureTestingModule({
    providers: [
      provideZonelessChangeDetection(),
      provideRouter([]),
      { provide: CapabilitiesService, useValue: { capabilities: signal(caps).asReadonly() } },
    ],
  });
  const fixture = TestBed.createComponent(ProjectsEntryButtonComponent);
  fixture.detectChanges();
  return fixture.nativeElement as HTMLElement;
}

describe('ProjectsEntryButtonComponent', () => {
  it('links to the projects page with an accessible name and a tooltip', () => {
    const root = render({
      projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
    });
    const link = root.querySelector('[data-testid="projects-entry"]');
    expect(link?.getAttribute('href')).toBe('/projects');
    expect(link?.getAttribute('aria-label')).toBe('Projects');
    expect(link?.getAttribute('title')).toBe('Projects');
  });

  it('is not rendered while projects are unavailable', () => {
    const root = render({
      projects: { available: false, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
    });
    expect(root.querySelector('[data-testid="projects-entry"]')).toBeNull();
  });

  it('is not rendered when the gateway sends no projects entry', () => {
    expect(render({}).querySelector('[data-testid="projects-entry"]')).toBeNull();
  });
});
