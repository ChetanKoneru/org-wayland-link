;;; org-wayland-link.el --- Capture Linux accessibility snapshots -*- lexical-binding: t; -*-

;; Version: 0.1.0
;; Package-Requires: ((emacs "28.1"))
;; SPDX-License-Identifier: GPL-3.0-or-later

;;; Commentary:
;; The Python helper reads the source before Emacs takes focus.  This bridge
;; validates that snapshot and opens an editable Org capture in its own frame.

;;; Code:
(require 'org)
(require 'org-capture)
(require 'org-src)
(require 'json)
(require 'cl-lib)
(require 'subr-x)
(declare-function notifications-notify "notifications" (&rest params))
(declare-function org-roam-capture "org-roam-capture"
                  (&optional goto keys &key filter-fn templates info))

(defgroup org-wayland-link nil
  "Capture links and selected text from Linux applications."
  :group 'org)

(defcustom org-wayland-link-url-key "u"
  "Org capture template key for source URLs."
  :type 'string :group 'org-wayland-link)

(defcustom org-wayland-link-selection-key "s"
  "Org capture template key for selected text."
  :type 'string :group 'org-wayland-link)

(defcustom org-wayland-link-frame-parameters
  '((name . "Org Wayland Capture") (width . 80) (height . 25))
  "Parameters for the frame created for capture."
  :type '(alist :key-type symbol :value-type sexp) :group 'org-wayland-link)

(defvar-local org-wayland-link--frame nil
  "Frame owned by this capture, if any.")

(defun org-wayland-link--validate (encoded)
  "Decode and validate a bounded base64 UTF-8 JSON snapshot ENCODED."
  (unless (and (stringp encoded) (<= (length encoded) 87384)
               (string-match-p "\\`[A-Za-z0-9+/]*=\\{0,2\\}\\'" encoded))
    (error "Invalid or oversized base64 snapshot"))
  (let* ((bytes (base64-decode-string encoded))
         (json (decode-coding-string bytes 'utf-8-unix)))
    (when (> (string-bytes bytes) 65536) (error "Snapshot exceeds 64 KiB"))
    (cl-loop for char across json
             when (> char #x10ffff) do (error "Snapshot contains invalid UTF-8"))
    (let* ((obj (json-parse-string json :object-type 'alist :array-type 'list))
           (required '(version application title url text selection))
           (url (alist-get 'url obj)) (text (alist-get 'text obj))
           (status (alist-get 'selection obj)))
      (unless (and (listp obj) (= (length obj) (length required))
                   (cl-every (lambda (key) (assq key obj)) required)
                   (eql (alist-get 'version obj) 1)
                   (cl-every (lambda (key) (stringp (alist-get key obj)))
                             '(application title url text selection))
                   (member status '("selected" "none" "unavailable")))
        (error "Invalid snapshot fields"))
      (unless (or (string-empty-p url)
                  (and (not (string-match-p "[[:cntrl:][:space:]]" url))
                       (string-match-p "\\`\\(?:https?://[^/]+\\|file:///[^/]*\\)" url)))
        (error "Snapshot URL must be http, https, file, or empty"))
      (if (equal status "selected")
          (when (string-blank-p text) (error "Selected text is blank"))
        (unless (string-empty-p text) (error "Text present without a selection")))
      (unless (or (equal status "selected") (not (string-empty-p url)))
        (error "Snapshot contains neither a URL nor selected text"))
      obj)))

(defun org-wayland-link--source-title (snapshot)
  "Return a single-line title from SNAPSHOT."
  (replace-regexp-in-string
   "[\r\n]+" " " (or (and (not (string-empty-p (alist-get 'title snapshot)))
                           (alist-get 'title snapshot))
                      (alist-get 'application snapshot))))

(defun org-wayland-link--body (snapshot)
  "Format SNAPSHOT as its source followed by literal selected text."
  (concat
   (if (string-empty-p (alist-get 'url snapshot))
       (format "Source: %s (%s)" (org-wayland-link--source-title snapshot)
               (replace-regexp-in-string "[\r\n]+" " " (alist-get 'application snapshot)))
     (org-link-make-string (alist-get 'url snapshot)
                           (org-wayland-link--source-title snapshot)))
   (when (equal (alist-get 'selection snapshot) "selected")
     (concat "\n\n#+begin_example\n"
             (org-escape-code-in-string (alist-get 'text snapshot))
             "\n#+end_example\n"))))

(defun org-wayland-link--finish (original &rest args)
  "Run ORIGINAL with ARGS and delete only this package's capture frame."
  (let ((frame (or org-wayland-link--frame
                   (and (frame-parameter nil 'org-wayland-link-owned)
                        (selected-frame)))))
    (prog1 (apply original args)
      (when (and (frame-live-p frame)
                 (frame-parameter frame 'org-wayland-link-owned))
        (delete-frame frame)))))

(advice-add 'org-capture-finalize :around #'org-wayland-link--finish)
(advice-add 'org-capture-destroy :around #'org-wayland-link--finish)

(defun org-wayland-link--capture (snapshot)
  "Start capture for SNAPSHOT; report errors from this deferred callback."
  (let (frame)
    (condition-case err
        (progn
          (when (cl-some (lambda (buffer)
                           (buffer-local-value 'org-capture-mode buffer))
                         (buffer-list))
            (error "An Org capture is already open"))
          (setq frame (make-frame (cons '(org-wayland-link-owned . t)
                                        org-wayland-link-frame-parameters)))
          (select-frame-set-input-focus frame)
          (let ((body (org-wayland-link--body snapshot)))
            (pcase (read-char-choice "Capture with [o] Org Capture or [r] Org-roam Capture: "
                                     '(?o ?r))
              (?o (org-capture-string
                   body (if (equal (alist-get 'selection snapshot) "selected")
                            org-wayland-link-selection-key org-wayland-link-url-key)))
              (?r (unless (require 'org-roam-capture nil t)
                    (user-error "Org-roam is not installed; install it or choose Org Capture"))
                  ;; Org consumes this binding when expanding the template's %i.
                  (let ((org-capture-initial body))
                    (org-roam-capture)))))
          ;; A template may finish immediately, or its prompt may be aborted.
          (if (bound-and-true-p org-capture-mode)
              (setq-local org-wayland-link--frame frame)
            (when (frame-live-p frame) (delete-frame frame))))
      ((error quit)
       (when (frame-live-p frame) (delete-frame frame))
       (let ((diagnostic (format "Org Wayland capture: %s" (error-message-string err))))
         (message "%s" diagnostic)
         (when (require 'notifications nil t)
           (condition-case nil
               (notifications-notify :title "org-wayland-link" :body diagnostic)
             (error nil))))))))

;;;###autoload
(defun org-wayland-link-receive (encoded)
  "Validate ENCODED and queue capture, returning before template prompts."
  (let ((snapshot (org-wayland-link--validate encoded)))
    (run-at-time 0 nil #'org-wayland-link--capture snapshot)
    '(org-wayland-link-queued)))

(provide 'org-wayland-link)
;;; org-wayland-link.el ends here
