import { DOCUMENT } from '@angular/common';
import { Component, inject, input, output, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { IconComponent } from './icon.component';

@Component({
  selector: 'app-topbar',
  imports: [RouterLink, IconComponent],
  template: `
    <header class="topbar" [class.workspace-header]="!!projectName()">
      <div class="row grow">
        @if (projectName()) { <a class="icon-btn" routerLink="/projects" aria-label="Volver a proyectos"><app-icon name="back" /></a> }
        <a class="logo" routerLink="/projects" aria-label="Ir a proyectos"><span class="logo-symbol"><app-icon name="layers" /></span>ReqLab</a>
        <span class="sep"></span>
        @if (projectName()) { <h1 class="project-name">{{ projectName() }}</h1> }
        @else { <span class="muted desktop-only" style="font-size:12px">Laboratorio de requisitos</span> }
      </div>
      <div class="row">
        <span class="prototype">{{ projectName() ? 'PROYECTO ACTIVO' : 'APLICACIÓN WEB' }}</span>
        <button class="btn soft theme-toggle" type="button" (click)="toggleTheme()" [attr.aria-pressed]="darkTheme()">
          {{ darkTheme() ? 'Tema claro' : 'Tema oscuro' }}
        </button>
        @if (!projectName()) {
          <button class="icon-btn" type="button" title="Configuración" aria-label="Abrir configuración" (click)="settingsRequested.emit()"><app-icon name="settings" /></button>
        }
      </div>
    </header>
  `,
})
export class TopbarComponent {
  private readonly document = inject(DOCUMENT);
  readonly darkTheme = signal(this.document.defaultView?.localStorage.getItem('reqlab-theme') === 'dark');
  readonly projectName = input('');
  readonly projectId = input('');
  readonly exportEnabled = input(false);
  readonly settingsRequested = output<void>();

  constructor() {
    this.applyTheme();
  }

  toggleTheme(): void {
    this.darkTheme.update((dark) => !dark);
    this.applyTheme();
    this.document.defaultView?.localStorage.setItem('reqlab-theme', this.darkTheme() ? 'dark' : 'light');
  }

  private applyTheme(): void {
    this.document.documentElement.dataset['theme'] = this.darkTheme() ? 'dark' : 'light';
  }
}
