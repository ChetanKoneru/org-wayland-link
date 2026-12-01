;;; test-org-wayland-link.el --- Capture bridge tests -*- lexical-binding: t; -*-
(require 'ert)
(require 'notifications)
(add-to-list 'load-path (expand-file-name ".." (file-name-directory load-file-name)))
(require 'org-wayland-link)

(defun org-wayland-link-test--encoded (&rest overrides)
  "Make an isolated fixture with OVERRIDES."
  (let ((obj (copy-tree '((version . 1) (application . "An app")
                          (title . "Quoted \"title\" λ") (url . "https://example.test/a")
                          (text . "") (selection . "none")))))
    (dolist (pair overrides) (setf (alist-get (car pair) obj) (cdr pair)))
    (base64-encode-string (encode-coding-string (json-encode obj) 'utf-8) t)))

(ert-deftest org-wayland-link-validation ()
  (should (equal (alist-get 'title (org-wayland-link--validate (org-wayland-link-test--encoded)))
                 "Quoted \"title\" λ"))
  (dolist (overrides '(((version . 2)) ((version . 1.0)) ((title . nil))
                        ((selection . "unknown")) ((text . "Stale"))
                        ((selection . "selected") (text . " \n"))
                        ((url . "javascript:alert(1)")) ((url . "https://bad.test/\n"))
                        ((url . "")) ((unexpected . "extra"))))
    (should-error (org-wayland-link--validate (apply #'org-wayland-link-test--encoded overrides))))
  (dolist (encoded (list "%%%" "" (base64-encode-string "{" t)
                         (base64-encode-string (unibyte-string 255) t)
                         (base64-encode-string (make-string 65537 ?a) t)))
    (should-error (org-wayland-link--validate encoded))))

(ert-deftest org-wayland-link-receive-defers-valid-capture ()
  (let (queued)
    (cl-letf (((symbol-function 'run-at-time)
               (lambda (&rest arguments) (setq queued arguments))))
      (should (equal (org-wayland-link-receive (org-wayland-link-test--encoded))
                     '(org-wayland-link-queued)))
      (should (eq (nth 2 queued) #'org-wayland-link--capture))
      (should (equal (alist-get 'url (nth 3 queued)) "https://example.test/a"))
      (setq queued nil)
      (should-error (org-wayland-link-receive "bad!"))
      (should-not queued))))

(ert-deftest org-wayland-link-literal-text-does-not-close-example-block ()
  (let* ((snapshot (org-wayland-link--validate
                    (org-wayland-link-test--encoded
                     '(selection . "selected") '(text . "* TODO literal\n#+end_example\n"))))
         (body (org-wayland-link--body snapshot)))
    (should (string-match-p (regexp-quote "#+begin_example\n,* TODO literal\n,#+end_example\n") body))
    (should (string-prefix-p "[[https://example.test/a]" body))))

(ert-deftest org-wayland-link-generic-selection-has-attribution ()
  (let ((body (org-wayland-link--body
               (org-wayland-link--validate
                (org-wayland-link-test--encoded
                 '(selection . "selected") '(text . "A selection") '(url . "")
                 '(title . "A\nwindow") '(application . "Any\rapp"))))))
    (should (string-prefix-p "Source: A window (Any app)\n\n#+begin_example" body))))

(defmacro org-wayland-link-test--frames (&rest body)
  "Run BODY in an isolated buffer with fake frames and capture API."
  (declare (indent 0) (debug t))
  `(with-temp-buffer
     (let (created deleted captured notification (live t))
       (cl-letf (((symbol-function 'buffer-list) (lambda () nil))
                 ((symbol-function 'read-char-choice) (lambda (&rest _) ?o))
                 ((symbol-function 'make-frame)
                  (lambda (parameters) (setq created parameters) 'owned))
                 ((symbol-function 'select-frame-set-input-focus) #'ignore)
                 ((symbol-function 'frame-live-p) (lambda (frame) (and live (eq frame 'owned))))
                 ((symbol-function 'frame-parameter)
                  (lambda (frame key) (and (memq frame '(nil owned)) (eq key 'org-wayland-link-owned))))
                 ((symbol-function 'selected-frame) (lambda () 'owned))
                 ((symbol-function 'delete-frame) (lambda (frame) (push frame deleted) (setq live nil)))
                 ((symbol-function 'notifications-notify) (lambda (&rest _) (setq notification t)))
                 ((symbol-function 'org-capture-string)
                  (lambda (text key) (setq captured (list text key))
                    (setq-local org-capture-mode t) nil)))
         ,@body))))

(ert-deftest org-wayland-link-templates-and-owned-frame-tracking ()
  (dolist (status '("selected" "none" "unavailable"))
    (org-wayland-link-test--frames
      (org-wayland-link--capture
       (org-wayland-link--validate
        (org-wayland-link-test--encoded
         (cons 'selection status) (cons 'text (if (equal status "selected") "Text" "")))))
      (should (equal (cadr captured) (if (equal status "selected") "s" "u")))
      (should (eq org-wayland-link--frame 'owned))
      (should (alist-get 'org-wayland-link-owned created))
      (should-not deleted))))

(ert-deftest org-wayland-link-finalize-and-abort-delete-only-owned-frame ()
  (org-wayland-link-test--frames
    (setq-local org-wayland-link--frame 'owned)
    (should (eq (org-wayland-link--finish (lambda () 'done)) 'done))
    (should (equal deleted '(owned))))
  (org-wayland-link-test--frames
    (setq-local org-wayland-link--frame 'ordinary)
    (org-wayland-link--finish #'ignore)
    (should-not deleted))
  (org-wayland-link-test--frames
    ;; Immediate-finish occurs before the buffer-local frame is recorded.
    (org-wayland-link--finish #'ignore)
    (should (equal deleted '(owned))))
  (org-wayland-link-test--frames
    (setq-local org-wayland-link--frame 'owned)
    (should-error (org-wayland-link--finish (lambda () (error "Cannot finalize"))))
    (should-not deleted)))

(ert-deftest org-wayland-link-prompt-abort-and-immediate-finish-clean-up ()
  (org-wayland-link-test--frames
    (cl-letf (((symbol-function 'org-capture-string) #'ignore))
      (org-wayland-link--capture (org-wayland-link--validate (org-wayland-link-test--encoded))))
    (should (equal deleted '(owned)))
    (should-not org-wayland-link--frame)))

(ert-deftest org-wayland-link-capture-error-or-quit-cleans-owned-frame ()
  (dolist (kind '(error quit))
    (org-wayland-link-test--frames
      (require 'notifications)
      (cl-letf (((symbol-function 'org-capture-string)
                 (lambda (&rest _) (signal kind '("Fixture failure")))))
        (org-wayland-link--capture (org-wayland-link--validate (org-wayland-link-test--encoded))))
      (should (equal deleted '(owned)))
      (should notification))))

(ert-deftest org-wayland-link-existing-capture-does-not-create-or-delete-frame ()
  (with-temp-buffer
    (setq-local org-capture-mode t)
    (let (created deleted)
      (require 'notifications)
      (cl-letf (((symbol-function 'make-frame) (lambda (&rest _) (setq created t)))
                ((symbol-function 'delete-frame) (lambda (&rest _) (setq deleted t)))
                ((symbol-function 'notifications-notify) #'ignore)
                ((symbol-function 'buffer-list) (lambda () (list (current-buffer)))))
        (org-wayland-link--capture (org-wayland-link--validate (org-wayland-link-test--encoded))))
      (should-not created)
      (should-not deleted))))

(ert-deftest org-wayland-link-prompts-for-backend-on-each-capture ()
  (dotimes (_ 2)
    (org-wayland-link-test--frames
      (let (choices)
        (cl-letf (((symbol-function 'read-char-choice)
                   (lambda (_prompt keys) (setq choices keys) ?o)))
          (org-wayland-link--capture
           (org-wayland-link--validate (org-wayland-link-test--encoded))))
        (should (equal choices '(?o ?r)))
        (should captured)))))

(ert-deftest org-wayland-link-roam-receives-initial-content-and-keeps-frame ()
  (dolist (status '("selected" "none"))
    (org-wayland-link-test--frames
      (let* ((snapshot (org-wayland-link--validate
                        (org-wayland-link-test--encoded
                         (cons 'selection status) (cons 'text (if (equal status "selected") "λ text" "")))))
             (org-capture-initial "Prior value")
             (original-require (symbol-function 'require))
             initial invoked)
        (cl-letf (((symbol-function 'read-char-choice) (lambda (&rest _) ?r))
                  ((symbol-function 'require)
                   (lambda (feature &rest args)
                     (if (eq feature 'org-roam-capture) t
                       (apply original-require feature args))))
                  ((symbol-function 'org-roam-capture)
                   (lambda (&rest args)
                     (should-not args)
                     (setq initial org-capture-initial invoked t)
                     (setq-local org-capture-mode t))))
          (org-wayland-link--capture snapshot))
        (should invoked)
        (should (equal initial (org-wayland-link--body snapshot)))
        (should (equal org-capture-initial "Prior value"))
        (should-not captured)
        (should-not deleted)
        (should (eq org-wayland-link--frame 'owned))))))

(ert-deftest org-wayland-link-roam-unavailable-reports-and-cleans-frame ()
  (org-wayland-link-test--frames
    (let ((original-require (symbol-function 'require)))
      (cl-letf (((symbol-function 'read-char-choice) (lambda (&rest _) ?r))
                ((symbol-function 'require)
                 (lambda (feature &rest args)
                   (unless (eq feature 'org-roam-capture)
                     (apply original-require feature args)))))
        (org-wayland-link--capture
         (org-wayland-link--validate (org-wayland-link-test--encoded)))))
    (should-not captured)
    (should notification)
    (should (equal deleted '(owned)))))

(ert-deftest org-wayland-link-backend-prompt-cancellation-cleans-frame ()
  (org-wayland-link-test--frames
    (cl-letf (((symbol-function 'read-char-choice) (lambda (&rest _) (signal 'quit nil))))
      (org-wayland-link--capture
       (org-wayland-link--validate (org-wayland-link-test--encoded))))
    (should-not captured)
    (should (equal deleted '(owned)))))

(provide 'test-org-wayland-link)
;;; test-org-wayland-link.el ends here
