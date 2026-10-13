# 외부 라이브러리 (그대로 복사한 배포 파일)

온프레미스 환경에서는 CDN을 쓸 수 없어 저장소에 함께 둔다. 파일을 직접 고치지 않는다.

| 파일 | 패키지 | 버전 | 라이선스 | 용도 |
|---|---|---|---|---|
| `marked.umd.js` | [marked](https://github.com/markedjs/marked) (`lib/marked.umd.js`) | 18.1.0 | MIT | 답변의 마크다운을 HTML로 변환 |
| `purify.min.js` | [DOMPurify](https://github.com/cure53/DOMPurify) (`dist/purify.min.js`) | 3.4.16 | MPL-2.0 또는 Apache-2.0 | 변환된 HTML에서 허용 목록 밖의 태그·속성 제거 |

갱신: `npm pack marked dompurify`로 받은 묶음에서 위 경로의 파일을 복사하고 이 표의 버전을 고친다.
